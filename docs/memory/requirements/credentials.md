# Requirements — Credential Management

> Part of Trinity's requirements set. Index & write-path rule: [requirements.md](../requirements.md).

---

## 3. Credential Management

### 3.1 Manual Credential Entry
- **Status**: ✅ Implemented
- **Description**: Add credentials via UI form with name, value, service

### 3.2 OAuth2 Flows
- **Status**: ✅ Implemented
- **Description**: OAuth2 authentication for Google, Slack, GitHub, Notion
- **Key Features**: MCP-compatible credential normalization

### 3.3 Credential Hot-Reload
- **Status**: ✅ Implemented
- **Description**: Update credentials on running agents without restart
- **Key Features**: Hot-reload via UI paste, writes `.env` and regenerates `.mcp.json`

### 3.4 Bulk Credential Import
- **Status**: ✅ Implemented
- **Description**: Paste `.env`-style KEY=VALUE pairs with template selector

### 3.5 Credential Requirements Declaration & Surfacing
- **Status**: ✅ Declaration schema shipped + surfaced on the catalog (ent#128); guided setup UI is ent#127
- **Description**: A template declares which credentials it needs in `credentials:`
  (names only, frozen) and optionally describes each one in the sibling
  `credential_setup:` (title / description / required / secret / format /
  setup_url / default). `template_service.normalize_credential_requirements()`
  joins the two BY NAME — base-set-plus-overlay, so `credential_setup:` can only
  decorate and the pair cannot drift — and every catalog entry carries
  `credential_requirements` plus a `required_credentials` count with
  platform-injected vars excluded.
- **Contract**: [`docs/schemas/trinity-agent-credentials.schema.json`](../../schemas/trinity-agent-credentials.schema.json)
  (authoritative), authoring guide in `docs/TRINITY_COMPATIBLE_AGENT_GUIDE.md` →
  "Declaring Credentials"
- **Correction (ent#128)**: this entry previously read "✅ Implemented — extract
  from `.mcp.json.template` and show configured vs missing status". Neither half
  was true: `extract_agent_credentials` (the extractor that reads
  `.mcp.json.template`) has **no production caller**, and no surface showed
  configured-vs-missing status — the catalog badge read a top-level
  `required_credentials:` key that no template defines, so it rendered 0 for
  everything. What ships now is the declaration schema and the catalog surface;
  the per-credential "configured vs missing" checklist is ent#127.

### 3.6 Guided Credential Setup (ent#127)
- **Status**: ✅ Implemented
- **Endpoint**: `GET /api/agents/{name}/credential-requirements` — **owner-only
  AND human-only** (`get_owned_agent_by_name` + `reject_agent_principal`). The
  credential inventory is an operator surface, so the read gate equals the write
  gate it drives: `get_authorized_agent_by_name` resolves an agent-scoped MCP key
  to the owner user carrying the owner's role, which would hand an agent the
  inventory of every sibling its owner can access — the whole fleet on a default
  admin-owned install. The coarse `/credentials/status` keeps the read gate
  because it returns a count and names nothing.
- **Description**: joins the §3.5 declaration (`normalize_credential_requirements`,
  `source_trust="deployed"`) against live in-container state. Status is collected
  by a fixed base64 `docker exec` probe (the #668 collector pattern, deliberately
  a SEPARATE probe — compat treats `.env` as existence-only by design and its
  payload feeds AI checks) returning **key names with a non-empty value, never
  values**, projected backend-side onto the declared set so an undeclared
  operator-added variable is never disclosed. No agent-server endpoint, so it
  works on the entire existing fleet the moment the backend updates — AC #3's
  audience is the ent#123 tokenless seeded fleet, and a checklist inert for
  every pre-release agent fails its own audience.
- **"Set" is defined as agreement with the agent's own exporter**
  (`agent_server/routers/credentials.py`), pinned by a parity test. A fresh
  `local:` agent's generated `.env` carries `KEY=` for every `env_file:`
  variable and a `github:` agent has no `.env` at all — absent ⇒ **missing**,
  never unknown; `unknown` means "we could not look".
- **States**: `ok` · `no_credentials_required` (a first-class ready state) ·
  `declaration_incomplete` (nothing declared but `${VAR}`s referenced in
  `.mcp.json.template` / `.env.example` — advisory rows, never required, never
  blocking; `.mcp.json.template` does not become a declaration authority) ·
  `degraded`, which **dominates the empty state unconditionally** because a
  degraded lookup and a genuinely credential-free agent produce an identical
  empty list and "Ready" is the one state nobody investigates.
- **Tri-states preserved**: per-variable `status` (set/missing/unknown) and
  `required` (true/false/`"unknown"`); platform-injected variables are excluded
  from the rows and counted separately.
- **`setup_url` rendering**: UTS-46 nontransitional canonical host with eTLD+1
  emphasis, failing **closed** to inert text (`services/setup_url_display.py`).
  A mitigation of the schema's IDN residual, not a closure — it does not catch
  subdomain deception, typosquats or a hostile destination behind a correct host.
- **Writes** reuse the existing owner-gated inject path — no new write surface.
- **Flow**: [`feature-flows/guided-credential-setup.md`](../feature-flows/guided-credential-setup.md)

### 3.7 Credential Vault — Public Surfaces (ent#279)
- **Status**: OSS-visible half shipped (MCP proxy tools + runtime secret-scrub
  seam + a gated Settings tab). The vault control plane and the agent-facing
  fetch are an **entitlement-gated module in the private submodule** — absent
  (404) on an OSS or unentitled build. This entry documents only the public
  half; the paid module's schema and internals are not in this repo.
- **Description**: a governed platform credential vault lets an admin store
  named, encrypted credentials and grant them per agent, so an agent can obtain
  a **shared** secret **by name at runtime** instead of every agent carrying its
  own injected copy. **Additive to CRED-002** — the file-injection path (§3.1–3.6)
  is untouched.
- **MCP proxy tools (license-blind, Invariant #13)**: `list_available_credentials`
  and `fetch_credential({name, execution_id?})` are public MCP tools that proxy
  to the entitlement-gated backend routes. On an OSS or unentitled build the
  routes are absent, so the tools **degrade** rather than throw:
  `list_available_credentials` returns the `enabled:false` shape (mirrors
  `list_runnable_skills`), `fetch_credential` returns a `{success:false, error, …}`
  flag shape (mirrors `call_a2a_agent`), each branching on the response body so
  the three cases stay distinct — `agent_key_required` (call it from an agent
  context) ≠ not-licensed ≠ not-available-on-this-build — and a human operator on
  a user-scoped key is never told an entitled feature "doesn't exist".
- **Entitlement-gate shape**: the control plane and the fetch surface sit behind
  the generic `requires_entitlement("credential_vault")` seam (see §Enterprise
  Modules in [architecture.md](../architecture.md)); `credential_vault` surfaces
  in `enterprise_features` only on an entitled build. The MCP tools ship in the
  OSS bundle regardless — they are the public proxy.
- **Runtime secret-scrub seam** (`services/runtime_secret_scrub.py`): a fetched
  credential reaches the agent as a plaintext MCP tool result **by design**, but
  its live value must not survive verbatim into any durable backend sink (the
  transcript, the exec-log, or an idempotency response-snapshot replayed for
  24h). A generic OSS mechanism closes that: a producer **stages** the value by
  identity (fail **closed** — an unstageable value refuses delivery), and the
  execution-terminal persistence chokepoints **scrub** every staged value out of
  the persisted output (marker `***REDACTED***`, three renditions, longest-first)
  **before** the row is written. The scrub side fails **open** — the terminal
  must persist, and the pattern-based `utils/credential_sanitizer` still runs.
  Global 24h-TTL Redis store holding only encrypted envelopes; behaviour-neutral
  when nothing is staged. Residuals (in-container `~/.claude/projects/*.jsonl`
  holds tool results verbatim; the 24h window; encodings beyond the three
  renditions) are stated in the flow doc.
- **Vue gating**: a Settings **Vault** tab is gated `requires:'credential_vault'`
  and renders only on an entitled build; the backend admin gate is the real
  boundary (an entitled non-admin sees the tab and gets a named admin-required
  state, matching the SSO-panel precedent).
- **Flow**: [`feature-flows/runtime-secret-scrub.md`](../feature-flows/runtime-secret-scrub.md)

---

### 3.7 Platform Credential Settings Encrypted at Rest (ent#435)
- **Status**: ✅ Implemented
- **Description**: The six `system_settings` rows that hold live third-party
  credentials — `anthropic_api_key`, `github_pat`, `google_api_key`,
  `slack_app_token`, `slack_client_secret`, `slack_signing_secret` — are
  persisted as AES-256-GCM envelopes under `<key>_encrypted`, never in cleartext
  (CWE-312). Closes the gap where Architectural Invariant #12's own table read as
  though everything was covered while these six were readable by any DB dump,
  backup, replica or snapshot **without** `CREDENTIAL_ENCRYPTION_KEY`.
- **The key NAME moves, not only the value**: the cleartext row is DELETED. A
  same-named key that may hold either form leaves "is this install encrypted?"
  unanswerable by inspection, which is the reported defect rather than a
  cosmetic detail; with the rename, `SELECT key FROM system_settings WHERE key
  IN (…)` returning nothing is itself the verification.
- **Sink guard**: `db.set_setting` raises `SecretSettingWriteError` (mapped to
  422) for a registered secret key **or** any merely credential-*shaped* key
  (`*_api_key` / `*_token` / `*_secret` / `*_pat` / `*_password` /
  `*_credentials`). It lives at the sink because the generic
  `PUT /api/settings/{key}` catch-all can address any key — the door #506,
  #1609, ent#12, #1644, ent#14 and ent#346 each found open — and because
  `system_settings` has more than one writer.
- **Lazy migration on read**: resolution is encrypted → legacy-cleartext
  (encrypted-and-deleted on sight) → env → `''`. A one-shot migration converts
  what is on disk once; the read path is what makes cleartext *transient* rather
  than merely absent, since a restored pre-fix backup or a direct DB write can
  put it back. Steady state costs one read and zero writes.
- **Fail direction is asymmetric on purpose**: fail-OPEN on read (an unreadable
  envelope degrades to the env var, never a 500 on the agent-start path) but
  never down to a stale legacy row, which would resurrect a replaced credential;
  fail-CLOSED on write (no encryption key ⇒ refuse, never silently store
  cleartext).
- **Documented exemption**: `slack_client_id` stays a plain row — an OAuth
  client_id is a public identifier emitted verbatim in the browser-visible
  authorize URL (the `whatsapp_bindings.account_sid` "(public)" precedent). It is
  recorded with its reason in `PUBLIC_CREDENTIAL_SHAPED_KEYS` so a later reader
  can tell *reviewed* from *overlooked*.
- **Dual-track** (Invariant #9): `secret_settings_encryption` (SQLite) + Alembic
  `0041_secret_settings_encryption` (PostgreSQL — the backend the defect was
  reported on). Both call one `plan_migration`, because the two drivers cannot
  share SQL but must not disagree on policy. Hard-fails on a missing encryption
  key only when there is something to encrypt, so a fresh install still boots.
  `downgrade()` is a deliberate no-op: the honest inverse is "write these live
  credentials back in cleartext".
- **Rotation**: `scripts/deploy/rotate-credential-key.py` gains a row-keyed
  `system_settings` pass, which also closes the pre-existing gap that left
  `elevenlabs_api_key_encrypted` / `a2a_outbound_endpoints_encrypted` out of
  every key rotation (an envelope-in-a-row is invisible to a column sweep).
- **Operator follow-up**: encryption protects the DB going forward only —
  historical backups still hold the plaintext, so the affected tokens must be
  rotated. Runbook:
  [`docs/migrations/SECRET_SETTINGS_ENCRYPTION_2026-08.md`](../../migrations/SECRET_SETTINGS_ENCRYPTION_2026-08.md).

---

### 3.8 Platform Keys in the First-Run Flow — No Terminal (ent#582)
- **Status**: ✅ Implemented
- **Description**: The first-run overlay (ent#581) configures every credential an
  instance needs from the browser. The chassis owns the sequence; this entry owns
  the two credential steps' content and validation and the backend they write
  through. Every write goes through the same endpoints Settings → Integrations
  uses — no parallel path.
- **`claude` step (the only required step)**: two tabs — *Subscription token*
  (`sk-ant-oat01-…`, from `claude setup-token` on the operator's own machine) and
  *API key* (`sk-ant-api…`, created in the browser at console.anthropic.com, so
  there is always a path with no terminal at all). The copy says plainly that
  without a credential no agent can run. A credential is **validated before it is
  accepted**: format client-side, then a live check (`POST /api/subscriptions/test`
  — one `max_tokens=1` probe on the token, the #471 headroom probe's request;
  `POST /api/settings/api-keys/anthropic/test`). The step emits `complete` only
  after a validated save. An `sk-ant-oat` token pasted into the API-key tab is
  refused client-side AND server-side with the spec's copy: *"That key was
  rejected. API keys start with `sk-ant-api` — this one starts with `sk-ant-oat`,
  which is a subscription token. Paste it on the Subscription token tab instead."*
- **The first credential reaches the agents that already exist**: agents created
  before any credential (the ent#124 seeded fleet, Cornelius, `trinity-system`)
  were baked with no Claude auth — #74 auto-assign runs only at create and nothing
  re-bakes a running container. So when a write makes the install go from *no
  Claude credential* to *one* (`POST /api/subscriptions`,
  `PUT /api/settings/api-keys/anthropic`), every agent that could not
  authenticate is connected. Candidates are the DB agent rows (not the container
  list, which reads empty on a Docker fault): Claude runtime, not ephemeral, no
  subscription, `use_platform_api_key` on, and **no successful execution ever** —
  a success proves the agent authenticates another way (its own `.env` key or a
  terminal login) that a subscription would shadow (#2114). A subscription is
  assigned to each; agents whose container is running are restarted in the
  background so the new env is baked (an auth-mode change is a recreate), except
  one with a **running execution** (left alone; it picks the credential up on its
  next start) or whose env already carries it. Agents with `use_platform_api_key`
  off are never touched; an install that already had a credential is never
  touched. Both responses carry `connected_agents: int` — how many agents now use
  it. Because first-run seeding runs in the background right after `/setup`, a
  seed pass that created agents re-runs the same idempotent connect at its end, so
  an agent whose create straddled the save is not left without a credential.
  After this step the operator can reach a running execution with nothing else
  configured.
- **`claude_auth_configured`** (feature flags) is true for every credential the
  step accepts — a platform API key (settings or env) OR any registered
  subscription — resolved by one helper
  (`subscription_service.is_claude_auth_configured`) that both the flag and the
  first-credential check use. The chassis refreshes it with
  `stores/sessions.js::loadFeatureFlags(true)`.
- **`keys` step (optional, each skippable)**: GitHub PAT · email provider (Resend)
  · Gemini. Each names where to get the key (provider link), links the Trinity
  docs page, states the consequence of skipping (no email-code sign-in; no voice
  and no generated agent avatars) and where to do it later (Settings →
  Integrations, where every key stays manageable).
- **Resend** (`PUT/DELETE /api/settings/api-keys/resend`, `POST …/resend/test`):
  the key persists as `resend_api_key` (added to `SECRET_SETTING_KEYS`, so
  AES-256-GCM under `resend_api_key_encrypted`); the "send from" address persists
  as the plain setting `email_from_address`. Resolved per send: settings → env
  (`RESEND_API_KEY`, `SMTP_FROM`). A Resend key **saved in Settings selects Resend
  as the provider** — a fresh install's `.env` says `EMAIL_PROVIDER=console`, and
  a key the env silently overrides would be a dead end. The live test lists the
  account's domains and refuses a from-address whose domain Resend has not
  verified (Resend rejects that send), naming the verified ones.
- **Gemini** (`PUT/DELETE /api/settings/api-keys/gemini`, `POST …/gemini/test`):
  persists through the existing ent#435 `google_api_key` secret (the platform
  already coalesces `GOOGLE_API_KEY` into its Gemini key). Every platform Gemini
  consumer (voice, Workspace/VoIP/Brain Orb voice, Telegram transcription, image
  and avatar generation, the feature flags) resolves it at call time: encrypted
  setting → `GEMINI_API_KEY` → `GOOGLE_API_KEY` env. No restart.
- **Write gates**: every new endpoint is `assert_admin` (rejects agent principals
  itself — never `require_role("admin")`); key values are never logged or echoed
  (masked reads, audit rows record set/cleared only). No schema change —
  `system_settings` rows only.

---

### 3.8a Connect a Claude Subscription by Pasting a Token (trinity-enterprise#1354)
- **Status**: ✅ Implemented
- **Description**: When an agent first needs Claude, the credential card
  shows three short steps: open a terminal on your own computer, run Claude's
  own `claude setup-token`, paste the token it prints into the card. The same
  field takes an Anthropic API key instead. The instance starts no sign-in with
  the provider and exchanges no code.
- **Routing by shape**: `sk-ant-oat01-…` is tested with `POST /api/subscriptions/test`
  and registered as `primary` through `POST /api/subscriptions` only once the
  test passes, so a bad paste leaves an existing subscription and its agents
  untouched; `sk-ant-api…` is tested with `POST /api/settings/api-keys/anthropic/test`
  and saved through `PUT /api/settings/api-keys/anthropic` only once it passes
  (the Settings page itself is unchanged). A provider that cannot be reached
  answers "check unavailable" (503), not a rejection. A paste containing `#` (a sign-in code) is refused with a
  plain message that a token is expected; any other value is refused the same
  way. Nothing is stored on a refusal.
- **One card, either name**: the assistant's first-session key step asks under
  `ANTHROPIC_API_KEY`; the instance treats `ANTHROPIC_API_KEY` and
  `CLAUDE_SUBSCRIPTION` (no agent) as this same card, and the panel posts the
  name the assistant asked under, so its "Provided:" line names what was asked.
  A card kept from an earlier conversation behaves the same.
- **Record**: a registration through the card writes one audit row — the name
  and the actor, never the value. The value never reaches the chat, a model, a
  log line or an execution record.
- **Gate**: the routes it calls are admin-only, as on the Settings page.

---

### 3.9 The Git Credential Source of Record (trinity-enterprise#615)

Git authentication is a **resolution ladder**, not a stored URL. Before
ent#615 the source of record was the remote URL itself
(`<scheme>://oauth2:<PAT>@<host>/…`), which is why `github_pat_propagation_service`
could state that "`.env` is not where git authenticates from". That is now
inverted, and the inversion is the point: a URL is persisted and echoed, a
ladder is resolved per operation.

The ladder, resolved in the container by `/usr/local/bin/git-credential-trinity`:

| Rung | Where | Written by |
|---|---|---|
| 1 | `/home/developer/.env` → `GITHUB_PAT` | `github_pat_propagation_service` over HTTP (primary, also runs `sync_process_env()`), and `git_service.write_container_github_pat` over `docker exec` (the belt — `docker exec` works while the agent server is wedged, restarting or OOM) |
| 2 | Container `Config.Env` → `GITHUB_PAT` | `lifecycle._apply_git_env_from_db` at create/recreate |
| 3 | `/home/developer/.trinity/git-credential` (0600) | The ent#615 sweep — a credential rescued from a legacy URL, or seeded by a caller that already holds one |

`.env` is **first**, not last: it is the rung a no-restart change reaches
(#1264, #1967), while `Config.Env` is immutable until the next recreate. Rung 3
is **last** so it can only ever serve an agent that has nothing else, which is
exactly the orphan case it exists for.

Rung 3 is deliberately NOT `.env` and NOT the per-agent DB row. `.env`'s
`GITHUB_PAT` is exported as `GH_TOKEN`/`GITHUB_TOKEN` and gates the ent#123
push blackhole, so writing that name would be a privilege **grant**; the DB
row arrives at the same grant one recreate later, via `_apply_git_env_from_db`.
`.trinity/*` is ignored contents-only (#2070), so the file is never committed.

Under **Invariant #12** nothing here changes where a credential is *stored* —
`agent_git_config.github_pat_encrypted` and `users.github_pat_encrypted` remain
AES-256-GCM envelopes. What changed is how git *reads* one.

**Full requirement**: `docs/memory/requirements/github.md` §11.16.
**Security surface**: `docs/memory/requirements/security.md` §20.9b.

### 3.10 A Credential Handed in the Chat (trinity-enterprise#1066)

- **Status**: ✅ Implemented (OSS core).
- **Need**: a person who works with an agent only in the Workspace (the ent#837
  `user` rung) has no Credentials tab and cannot reach
  `POST /api/agents/{name}/credentials/inject`. When the agent needs a key, the
  only channel left was the chat — and a value typed there is persisted in the
  thread, the execution log and the agent's next prompt.
- **Behaviour**:
  - The agent asks **by name** with the MCP tool `ask_for_credential(name, why)`:
    a `credential` ask (`context.credential_name`), addressed to the reader the
    platform picks (below), never one the agent names. No options;
    the name is a variable name of at most 64
    characters, never one the platform or the agent runtime writes itself
    (`services/credential_ask_policy.py`, mirrored from the agent image and held
    in parity by test; the names the platform injects at creation included),
    never one that the agent's runtime or a program the platform runs for the
    agent (git, gh, npm, the MCP client, telemetry) reads to choose the
    account, identity or endpoint it uses (every name in such a program's own
    namespace, such as `ANTHROPIC_*`, `CLAUDE_*`, `CODEX_*`, `GEMINI_*`,
    `npm_config_*`, gh's token names, and on the agent's own runtime its
    model key and the namespaces of the services its own tools sign in to,
    such as OpenCode's web search `EXA_*` and `PARALLEL_*`; the runtime is
    read from the agent's container, off the event loop and within 5 s,
    when the ask is raised and again when it is answered; the
    Nevermined payment key the platform writes at a bind),
    and the name of a secret: it ends in `_API_KEY`, `_KEY`, `_TOKEN`,
    `_SECRET`, `_PASSWORD`, `_PASSPHRASE`, `_PAT` or `_CREDENTIAL` (any case).
    A variable that is not a secret (a URL, a path, a program option) is the
    owner's to set in the agent's Credentials, and the refusal (422
    `invalid_credential_name`, reason `not_a_credential_name`) says so. One
    named exception: the OpenCode runtime's documented `.env` settings that
    are not a secret (its model lists, image and context switches, stall
    watchdog) may be asked for; a provider's key is the owner's to set.
    Asked for, such a setting is stored only if its value passes the secret
    field's minimum length (8 characters, the identity scrub's floor), so in
    practice a model list can be filled from an ask and a number or a yes/no
    setting cannot: the owner sets those. The
    same rule holds when the ask is answered and on the receiving side of a
    delivery (`mode: "merge"`). It is the ask's rule only: the assistant
    panel's credential card (the platform's assistant proposes the variable's
    name and a person who manages the agent types the value) keeps the rule
    that card had before, refusing
    only a name the platform writes into every agent or one the agent does
    not take from its `.env` (`credential_ask_policy.credential_name_problem`;
    the ask's is `ask_name_problem`, never looser), and the runtime is not
    read for it. A value stored while the agent ran one
    runtime stays in `.env` if the agent is later recreated on another; the
    answer-time check covers pending asks only. With no single person to ask it is refused (422
    `no_person`).
  - The reader must be able to open the secret field, the only way a
    credential ask is answered (#4579): the agent's primary person when the
    agent is on their Workspace roster (shared with them, or theirs), else
    the agent's owner when it is on the owner's; a deactivated account is
    not a reader, and neither is an email blocked from the Workspace (the
    client block, #4599). When neither can open it the ask is refused (422
    `role_cannot_open_agent`, naming roles and never a person) and nothing
    is filed (`role_addressing.resolve_credential_reader`). A pending
    credential ask is re-addressed by the same rule.
  - The refusal keeps the one code and names its real cause and remedy
    (#4599): make sure the agent is shared with its primary person and that
    they can sign in (a seated primary and the owner both cannot open it;
    the remedy says what to check, never which one fails); assign a primary person and share the
    agent with them (nobody is seated and the owner cannot open it); check
    the owner's access to the Workspace (the owner is the primary person);
    set the credential on the agent directly (a system agent, which is in
    nobody's Workspace); or try again in a few minutes (the platform could
    not check, and a primary who could not be checked is never passed over
    for the owner). It never says which account state stops a person.
  - A `type: "credential"` entry in the queue file
    (`~/.trinity/operator-queue.json`) is addressed by the same chain and
    runs the kind's own raise checks (#4599): the platform picks the reader
    and the entry's `addressed_to_email` is ignored. An entry that cannot be
    filed is held, not ingested: no row is created, the entry stays
    `pending`, and its id is listed in the file's `platform.ingestion` block
    under `role_cannot_open_agent`, `no_person` or `invalid_credential`. A
    lookup that failed holds the entry for the cycle with no marker, and it
    is read again on the next cycle.
  - The person sees a **masked secret field** in the thread (and wherever the
    ask card renders: Inbox, rail, agent page) and types the value there. It is
    posted once to `POST /api/enterprise/client-portal/asks/{id}/credential`
    (a person only), and the field is emptied before the request goes out.
  - The value is written to **one line of the agent's `.env`** through the
    agent's own read/inject endpoints (`services/credential_sink.py`), so the
    agent's next turn sees it without a restart (#1999). It is staged in the
    runtime identity scrub first (ent#279) — no delivery without the scrub armed.
  - The ask ends answered with the response `provided`; the agent's wake says the
    name is set and to read it from the environment. The thread shows
    "NAME provided". The value never reaches the ask row, its answer, the wake,
    the audit row (`credentials` / `chat_provide`: name and ask id only), a log
    line or a refusal message.
  - A credential ask is answered **only** through the field: an operator's
    respond box, a Workspace typed answer and a direct `answer(...)` are refused
    (422 `credential_answer_via_field`), and the Operating Room shows no respond
    box for the kind. Dismiss works as for any ask.
  - Refusals are named: `agent_not_running` (409), `env_busy` (409),
    `scrub_unavailable` / `agent_unreachable` (503), `invalid_value`,
    `env_too_large`, `invalid_credential_name` (422), `already_resolved`
    (`credential_written: true` when the value landed but the ask ended first —
    nothing is un-written).
- **Not in scope**: a vault target for the value (the sink is one function, so
  a second target can be added without touching the ask kind or the field); the
  paste guard on channel adapters (Slack, Telegram, voice). The live stream of a
  turn is not scrubbed (the ent#279 limit), so a model that echoes the value
  shows it once on screen, never in history.
- **Security surface**: `docs/memory/requirements/security.md` §20.11.
- **Flow**: [credential-in-chat.md](../feature-flows/credential-in-chat.md).

### 3.11 A Credential Handed Over to Another Instance (trinity-enterprise#1109, #1158)

- **Status**: ✅ Implemented (OSS core, platform half). The asking agent's
  wording around the ask (where the secret will live, who can read it, how to
  rotate it) and the "ask for each missing `credentials:` name before
  `apply_system`" prompting are the agent's own skill, not the platform's.
- **Need**: a hub Regent runs on one instance and builds agents on the
  person's own instance. The §3.10 sink lands the value in the ASKING agent's
  `.env` — the wrong place: the Regent must never hold the value, and the agent
  that needs it runs elsewhere. The ask needs a destination, and the delivery
  must merge into that agent's `.env` (the owner inject is a whole-file write).
- **Behaviour**:
  - **The instance form (trinity-enterprise#1158, preferred)** —
    `destination` is `{instance, agent_name}`: `instance` names an entry an
    admin registered under Settings → Integrations → Outbound A2A endpoints
    (by name, case-insensitive, or by id; 1..200 characters, else
    `destination_instance_invalid`), and the platform delivers under the key
    stored on that entry. **The asking agent holds no copy of that key**; its
    own `.env` is neither read nor written. The entry is resolved through
    `a2a_outbound.resolve_endpoint(asking_agent, ref)` — the call
    `call_a2a_agent` makes, so the reach is exactly "calling that endpoint
    today" — and reduced at raise to metadata (never the key). Named 422s at
    raise: `destination_invalid` (`ambiguous_shape` when `instance` comes with
    `instance_url`/`key_env`, `missing_field` when neither shape is complete),
    `destination_outbound_disabled`, `destination_not_approved` /
    `instance_unknown` (unknown and out of this agent's reach are one answer),
    `destination_instance_no_credential` (`no_credential` / `aauth` /
    `payment_token`: the entry holds no key Trinity can present as Bearer; an
    admin stores it on the entry). Stored as `{instance: <entry name>,
    endpoint_id, instance_url: <origin of the entry URL>, agent_name}`.
  - At delivery the key is resolved again, by the stored `endpoint_id`, and
    never cached: a rotated key is used for the next delivery; a removed,
    renamed-and-re-added or emptied entry refuses by the same names
    (nothing sent); an entry now pointing at another host than the person read
    is `destination_not_approved` / `instance_moved` (the agent raises again);
    a key that cannot travel as a header is `destination_key_invalid` (422).
    The POST is the same pinned merge inject as below, under
    `Authorization: Bearer <entry key>`. **One audit row per delivery**,
    `credentials` / `credential_instance_delivery` with the name, the ask id,
    the entry name and id, the destination (host + agent), the outcome
    (`delivered` or the refusal code) and `may_have_written` — written in a
    `finally` on success and on every refusal, never a value or key. The two
    rows below (`credential_delivery_attempt`, `credential_delivered`) are for
    the `key_env` form only.
  - **The entry key needs inject rights on the receiving instance**: its
    `POST /api/agents/{agent}/credentials/inject` is `require_person` (a
    `user`-scoped key qualifies). A key registered for A2A messaging only
    refuses every delivery with `destination_key_refused` ("refused the key
    registered for that Trinity"; the admin rotates or re-scopes it on the
    entry).
  - **Key reuse, stated** (accepted within the ruling): (a) if the entry key
    is user- or admin-scoped on the receiving instance, any agent here that
    can resolve the entry may ask a person to send a value to any agent that
    key reaches there — each delivery person-gated (the person reads the
    agent and host first) and audited; under OSS the registry is
    platform-wide, so that is every agent here, and per-agent narrowing is a
    grant at the resolve point; (b) an entry that is not a Trinity (a
    vendor's A2A URL) would receive the key and the person's value at
    `/api/agents/{agent}/credentials/inject` — the person sees that host
    before typing.
  - **Fail closed on an unreadable destination**: an ask row that carries
    `context.credential_destination` which parses as neither shape is refused
    at answer time with 409 `destination_unreadable`, and nothing is written
    anywhere (before ent#1158 it fell through to the asking agent's own
    `.env`). Rollback caveat: code from before ent#1158 reads an `instance`
    row as no destination and writes locally, so pending `credential` asks
    carrying `credential_destination.instance` must be ended before rolling
    back across the release.
  - **The key_env form (ent#1109, the older form, still supported)** —
    `destination` is
    `{instance_url, agent_name, key_env}`: the other instance's base URL —
    **an instance an admin has approved**: its origin (scheme + host + port)
    must match an endpoint in the outbound A2A endpoint registry (Settings →
    Integrations → Outbound A2A endpoints; read through the effective
    provider, so a module that scopes endpoints per agent counts) — the
    agent there, and the NAME of the variable in the ASKING agent's own
    `.env` that holds its key to that instance. In this form the registry
    entry is the approval only and the key comes from the asking agent's
    `.env`; the instance form above uses the entry's key instead. Since
    ent#1158 the raise route reads that variable first (off the loop, 5 s;
    the same `classify_key` delivery uses) and refuses
    `destination_key_env_missing` / `destination_key_invalid` (422, the
    message naming `destination.instance` as the way forward); an unreadable
    file or a stopped agent decides nothing. The key itself never
    travels through the tool call or the ask. **The outbound A2A kill switch
    governs this path**: with outbound A2A off (default) a destination is
    refused. Stored on the ask row as `context.credential_destination`,
    validated at raise time with named 422s (`destination_url_invalid`,
    `destination_agent_invalid`, `destination_key_env_invalid`,
    `destination_not_approved`, `destination_outbound_disabled`, each with a
    `reason`; the first two name where an admin registers the instance); no
    resolver runs at raise time; a destination on any other ask kind is
    refused (`destination_on_non_credential`).
  - The person sees the same masked field, with the destination in plain words
    ("for the agent lopez-digest on the Trinity at hub.example.com" — never
    "your": nothing here ties the host to the person; the admin's registry ties
    it to the platform): the
    Workspace projection carries `credential_destination: {agent_name, host}` —
    never the key's name. The agent's receipt carries the same view.
  - On Send the sink (`services/credential_sink.py`) stages the value in the
    scrub as before, then (key_env form): holds `key_env` to the credential
    ask's rule with the asking agent's runtime, read off the loop for a name
    some runtime reserves (422 `destination_key_env_invalid`, 409
    `runtime_unreadable`; nothing read or sent; a pending ask raised before
    the rule lands here, and its card still shows where the value was to
    go), reads the asking agent's key BY NAME from its own
    `.env` through the agent's read endpoint (`destination_key_missing`, 409,
    when the agent holds no such variable; `destination_key_invalid`, 409,
    when it cannot travel as a header; the asking agent must be running),
    re-checks the switch and the registry, resolves the URL off the loop at
    delivery time and pins the connection to the resolved address (the A2A
    transport: capped body, total deadline, redirects refused), audits the
    attempt (`credential_delivery_attempt`) BEFORE the request leaves, and POSTs
    `POST {instance_url}/api/agents/{agent}/credentials/inject` with
    `{mode: "merge", env: {NAME: value}}` under `Authorization: Bearer <key>`.
    Nothing is written on the hub; after a 2xx the staged value is removed —
    nothing rests on the hub after delivery. Audit
    `credentials` / `credential_delivered` with the name, the ask id and the
    destination (host + agent), never the value or the key.
  - Delivery failures are named, and each but `destination_name_refused` is a plain retry: `destination_outbound_disabled`
    / `destination_not_approved` (422, the switch or the registry changed since
    the ask), `destination_url_invalid` (422, the URL no longer validates),
    `destination_unreachable` (503 — connect failure: nothing was written; a
    timeout after the request left: the value may have been written and stays
    staged), `destination_key_refused` (409, the instance answered 401/403),
    `destination_agent_missing` (409, 404 there — no such agent, or one the key
    cannot reach), `destination_unconfirmed` (503, a 5xx or an unreadable
    answer — "may or may not have been stored", the value stays staged: the
    receiving route's own 503 means exactly that), `destination_name_refused`
    (422, the receiving route refused the name: sending it again cannot change
    that, so the words say to dismiss the ask and the Workspace field turns
    off), `destination_refused` (409, any other non-2xx or a redirect, with
    the status). A refusal that cannot have written unstages the value, so
    "nothing was stored" holds for the scrub too. The receiving route keeps
    its 5xx for "may or may not": a runtime it cannot read is a 409
    `runtime_unreadable` (nothing written), which the sending side reads as a
    plain retry. Its 422 is a name it will not set, so a file with no room
    (`env_too_large`) is a 409 there too. The sending side reads only the
    status: a receiving Trinity without this change answers 422 for a full
    file, and a request it cannot parse is 422 too; both are shown as a
    refused name, and nothing was stored in either case.
  - The receiving instance's `POST /api/agents/{name}/credentials/inject` gains
    `mode: "merge"` with `env: {NAME: value}`: read `.env` through the agent
    (only a file the agent proves absent is empty), set the named lines in
    place, every other byte kept, under the sink's per-agent lease — the same
    leaf the §3.10 sink writes with. The default `mode: "replace"` with `files`
    is byte-for-byte the existing whole-file contract. The gate is unchanged
    (`require_person`: a signed-in session or a `user`-scoped key — the Regent's
    key to the member instance is such a key, and the operator floor applies).
    Audited as `inject` with `mode` and the names.
  - A system manifest member may declare `credentials: [NAME, ...]` (variable
    names, validated); the parsed manifest carries it and the dry-run preview
    lists it per member. The platform prompts for nothing — that is the agent's.
    The list is read, never written from, so its names are held to the
    owner's own fill rule (§3.10), not the ask's: a name the owner sets (a
    connection string, a tool's own token) is listed as before, and a refused
    entry is named by position with the rule it breaks.
  - The wake for a delivered credential says the name was delivered to that
    agent on that instance and is NOT in the asking agent's environment.
- **Not in scope**: a vault as the hub's resting place (the scrub staging is
  the only transit store and it is cleared on delivery); retries the platform
  schedules itself (the person retries); the Regent's conversation.
- **Security surface**: `docs/memory/requirements/security.md` §20.11.
- **Flow**: [credential-in-chat.md](../feature-flows/credential-in-chat.md)
  (the destination path).

