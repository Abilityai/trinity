# Add-on framework — versioned hooks and integration points (ADDON-002)

> **One idea**: an add-on is a companion service the operator installs beside
> Trinity. Manifest v1 (ADDON-001, [addon-surface.md](addon-surface.md)) let it
> put **data** in the admin UI. Manifest v2 lets it take part in the platform
> through a fixed set of **declared, opt-in, admin-granted capabilities**:
> health, event subscriptions, policy hooks, agent tools, per-agent panels,
> report publishing and an emergency stop. Every capability is a named contract
> with a payload schema, a timeout and failure semantics. Nothing an add-on
> sends ever reaches the browser as code, and no add-on ever holds a Trinity
> user or admin credential.

Requirement: [infrastructure.md §8.15](../requirements/infrastructure.md).
Builds on: [addon-surface.md](addon-surface.md) (install, proxy, panels, settings, actions).

## Why a framework, not more endpoints

Operators run guardrail services (attestation, policy gateways, egress
proxies, kill switches) next to Trinity. With v1 they could show a page, but
they still could not *see* what the platform does (they scraped logs), *stop*
something before it happened (they wrapped Docker), give agents a governed
tool (they handed out raw credentials), or press a platform-wide stop button
(they called `docker stop` behind Trinity's back). Each of those is a seam
Trinity already has internally; v2 names them, versions them and puts an
admin grant in front of each one.

## Design rules

1. **Manifest-declared, admin-granted.** An add-on can only use a capability
   its manifest declares, and only after an admin enables it in
   Settings › Add-ons. The grant is bound to a **fingerprint** of the declared
   capabilities: a manifest that later asks for more is treated as disabled
   ("capabilities changed since approval") until an admin approves again.
2. **Never blocking by accident.** Events are asynchronous, bounded and
   dropped rather than queued without limit. Policy hooks are synchronous by
   design but carry a hard timeout (≤ 3 s) and an explicit failure mode.
3. **One outbound path.** Every call to an add-on goes through the ADDON-001
   proxy (`addon_service._call`): URL from the manifest only, single-label
   private Docker host checked at call time, pinned address, no redirects, no
   environment proxies, JSON only, 1 MiB cap.
4. **No user credentials.** An add-on calling Trinity authenticates as
   *itself* (`addon:<id>`) with a key derived from its own token file, and is
   limited to the scopes its granted capabilities imply. It never receives an
   MCP key, a JWT or the admin password; admin gates (`require_admin`) do not
   accept it.
5. **Everything audited.** Grants, refused grants, inbound calls, hook
   decisions that deny or fail, agent tool calls and emergency stops write an
   `audit_log` row with `source="addon"` and the add-on id.
6. **Explicit about what is not wired.** A capability whose hook site is not
   wired in this release is still a valid contract; the registry reports it as
   `wired: false` and the dispatcher answers `no_hook_site`, never a silent
   allow.

## Extension points found in the codebase

| Capability | Trinity seam | Code |
|---|---|---|
| Lifecycle / registry | the ADDON-001 manifest directory + `system_settings` for grants (no new table) | `services/addon_service.py`, `services/addon_registry_state.py` |
| Identity | a dedicated dependency on a dedicated router, outside `get_current_user` | `routers/addon_api.py`, `addon_identity.require_addon_scope` |
| Events — audit | `PlatformAuditService.log` (every audited action in one place) | `services/platform_audit_service.py` |
| Events — agent started | the end of `start_agent_internal` | `services/agent_service/lifecycle.py` |
| Events — execution finished | `_terminal_side_effects` (runs once per CAS-won terminal) | `services/event_dispatch_service.py` |
| Policy — agent start | the top of `start_agent_internal`, before any recreate or start side effect | `services/agent_service/lifecycle.py` |
| Policy — outbound channel message | `ProactiveMessageService.send_message`, before channel resolution | `services/proactive_message_service.py` |
| Reports | `report_service.create_report` (the store agents publish into) | `services/report_service.py` |
| Emergency stop | `fleet_ops_service` emergency stop (schedules paused, non-system agents stopped) | `services/fleet_ops_service.py` |
| Agent tools | a backend proxy route plus an MCP tool module (Invariant #13) | `routers/addon_tools.py`, `src/mcp-server/src/tools/addon_tools.ts` |
| Per-agent panels | the agent detail tabs | `views/AgentDetail.vue` |

Evaluated and **dropped**: an Operations / Dashboard widget slot (there is no
generic widget host on those pages, and the add-on nav page plus the per-agent
tab already cover the need; revisit when a widget host exists); skill or
template sources contributed by add-ons (skill sources already have their own
admin-registered, credentialed mechanism — an add-on can be registered there
like any other source, so a second path would only add a bypass); add-on
supplied browser code of any kind (out by ADDON-001's rule).

## Manifest v2

`manifest_version: 2` accepts every v1 field plus the fields below. A v1
manifest stays valid and behaves exactly as before (UI only, enabled by
default). A v1 manifest carrying a v2 field is refused with the field named.

```json
{
  "manifest_version": 2,
  "id": "guard",
  "name": "Guard",
  "version": "0.3.0",
  "base_url": "http://guard-panel:8790",
  "token_file": "guard.token",
  "trinity_version": ">=1.0.0 <2.0.0",
  "health": {"path": "/health", "interval_seconds": 60},
  "events": {"path": "/events", "types": ["audit.recorded", "agent.started", "execution.finished"]},
  "policy_hooks": [
    {"site": "agent.start", "path": "/hooks/agent-start", "timeout_ms": 1500, "failure_mode": "fail_closed"},
    {"site": "channel.outbound", "path": "/hooks/outbound", "timeout_ms": 800, "failure_mode": "fail_open"}
  ],
  "agent_tools": [
    {"name": "run_query", "description": "Run an allow-listed query.", "path": "/tools/run-query",
     "input_schema": {"type": "object", "properties": {"action": {"type": "string", "maxLength": 64}}, "required": ["action"]}}
  ],
  "agent_panels": [{"id": "posture", "title": "Guard posture", "path": "/agent-panels/posture"}],
  "reports": {"publish": true},
  "platform": ["emergency_stop"]
}
```

| Field | Rule |
|---|---|
| `trinity_version` | space-separated comparators `>= > <= < ==` over `MAJOR.MINOR.PATCH`; an add-on outside the range loads as **incompatible** (listed with the reason, cannot be enabled). A build whose version is `unknown` (a source checkout without `VERSION`) is treated as compatible and says so |
| `health` | `path` + `interval_seconds` 15–3600 (default 60) |
| `events.types` | 1–20 names from the event catalogue below; an unknown name is refused at load |
| `policy_hooks[]` | ≤ 10; `site` from the site catalogue; `timeout_ms` 100–3000 (default 1500); `failure_mode` `fail_closed`/`fail_open` (default `fail_closed`); one entry per site |
| `agent_tools[]` | ≤ 20; `name` `^[a-z][a-z0-9_]{1,47}$`; `input_schema` is the settings schema subset (flat, string/boolean/integer/number) |
| `agent_panels[]` | ≤ 10; same shape as `panels[]` |
| `reports.publish` | `true` grants the inbound `reports.publish` scope |
| `platform` | subset of `["emergency_stop"]` |

Every path obeys the ADDON-001 path rule (`^/[A-Za-z0-9._~/-]{0,200}$`, no
`..`, no `//`). **Capabilities** are the set of non-UI fields present:
`events`, `policy_hooks`, `agent_tools`, `reports`, `platform`. Health and
`agent_panels` are read-only UI contributions and do not need a grant beyond
enablement.

### Versioning

- `manifest_version` is the contract version for everything in this file.
  New optional fields can be added within v2; a field that changes meaning
  needs v3. Trinity accepts every version it knows (1, 2) and refuses a higher
  one with "manifest_version N is newer than this Trinity understands".
- Each payload Trinity sends carries `"version": 1` (event envelope, hook
  request, tool call). An add-on must ignore unknown fields; Trinity ignores
  unknown fields in add-on answers too (but validates the ones it reads).
- The event and hook-site catalogues are append-only. A site or type is never
  renamed; a retired one stays in the catalogue as `wired: false`.

## a. Lifecycle and registry

- **Install / discover**: unchanged from ADDON-001 — a manifest file in
  `TRINITY_ADDONS_DIR`, re-read on change. **Uninstall** = remove the
  manifest; the grant row is left behind but inert (an add-on that is not
  loaded is not consulted), and reinstalling the same capability set restores
  it.
- **State** per add-on, in the API (`GET /api/addons` → `state`):
  `enabled` · `disabled` (admin turned it off) · `pending_approval` (v2
  with capabilities, never approved) · `approval_stale` (capabilities changed
  since approval) · `incompatible` (outside `trinity_version`). Only
  `enabled` add-ons get events, hooks, inbound calls, tools, nav pages and
  per-agent panels. A refused manifest stays in `errors` as before.
- **Defaults**: a v1 manifest, or a v2 manifest with no capability, is
  `enabled` until an admin disables it (backwards compatible). A v2 manifest
  with any capability starts `pending_approval`.
- **Enable / disable**: `PUT /api/addons/{id}/state`
  `{"enabled": bool, "hook_failure_modes"?: {"<site>": "fail_open"|"fail_closed"},
  "hook_modes"?: {"<site>": "enforce"|"observe"}}`
  — `require_admin`, audited (`configuration` / `addon_state_change` with
  the fingerprint, the capability list, the stored `hook_modes` and the
  `grant_fingerprint`). A hook site left out of `hook_modes` is observed and
  nothing carries over from an earlier grant, so enforcing is always an
  explicit choice (see §e, enforcement mode). Enabling an `incompatible` add-on
  is a 409. The grant is stored in `system_settings['addon_grants']` (one JSON
  document; registered as a reserved setting so the generic settings
  catch-all cannot write it around the audit).
- **Health**: `GET <health.path>` → `{"status": "ok"|"degraded"|"down",
  "message"?: str, "checks"?: [{"name","status","message"?}] (≤ 20),
  "compliance"?: {"status": "pass"|"fail"|"unknown", "summary"?: str,
  "report_url"?: never}}`. Trinity polls on demand when an admin lists
  add-ons, cached for `interval_seconds`; an unreachable add-on is `down` with
  the proxy's reason. Shown as a badge in Settings › Add-ons and on the add-on
  page. Health is *advice*: it never changes whether hooks are consulted (a
  `down` add-on behind a fail-closed hook still blocks — that is the point of
  fail-closed).

## b. Identity and least privilege

An add-on calling Trinity is a principal of its own, `addon:<id>`, not a user.

- **Key**: derived from the token file Trinity already reads for the add-on —
  `inbound_key = hex(HMAC-SHA256(token, "trinity-addon-inbound-v1"))`. The
  add-on computes the same value. Derivation gives key separation from one
  provisioned secret (the add-on's bearer for Trinity→add-on calls, the event
  signing key and the inbound key are three different values), and rotating
  the token file rotates all three.
- **Request**: `X-Trinity-Addon: <id>` + `Authorization: Bearer <inbound_key>`
  on `/api/addon-api/v1/*` only. Compared in constant time. An add-on with no
  `token_file` has no inbound identity.
- **Scopes** are derived from granted capabilities, nothing else:
  `reports.publish` ← `reports.publish: true`; `platform.emergency_stop` ←
  `platform: ["emergency_stop"]`. A disabled, stale or incompatible add-on has
  no scopes. `GET /api/addon-api/v1/whoami` returns `{id, scopes}`.
- **Not a user**: the dependency does not go through `get_current_user`, so
  no admin gate, owner gate or agent-reach rule can ever see an add-on
  principal; there is no route where an add-on key equals a human.
- **Audit**: every inbound call (allowed or refused with a known add-on id)
  writes `source="addon"`, `actor_external_id="addon:<id>"`, the scope and
  the status.
- **Threats**: a leaked token file grants exactly the scopes above (and the
  ability to impersonate Trinity to the add-on, which the add-on's own token
  check already accepted). Scopes are coarse on purpose: the two inbound
  actions are rare and loud (both audited, the stop is rate-limited to one per
  60 s per add-on).

## c. UI contributions

Unchanged from v1 (nav page, panels, settings, actions) plus:

- **Per-agent panels** (`agent_panels`): an admin sees an **Add-ons** tab on
  an agent's page when an enabled add-on declares one.
  `GET /api/addons/{id}/agent-panels/{panel_id}?agent=<name>` (`require_admin`)
  checks the agent exists, then calls the declared path with the header
  `X-Trinity-Agent: <name>` — the agent name never enters the URL. Same block
  vocabulary and validation as v1 panels.
- **Settings › Add-ons** now shows, per add-on: state, health, compatibility,
  the capability list in plain words, the hook subscriptions with their
  mode (a toggle; enforcing asks for confirmation), effective failure mode,
  whether each site is wired and what an observe-mode hook would have
  refused, and the event subscriptions. An admin enables, disables or
  re-approves from there; the approval dialog lists each hook in observe
  mode with an enforce switch.

## d. Event subscriptions (outbound, asynchronous)

Catalogue (`version: 1`):

| Type | Fired from | `data` | Wired |
|---|---|---|---|
| `audit.recorded` | `PlatformAuditService.log` after the row is written | `{event_id, event_type, event_action, actor_type, actor_id, target_type, target_id, source, timestamp, details}` — no actor email or IP | yes |
| `agent.started` | end of `start_agent_internal` | `{agent_name, recreated, recreate_reason}` | yes |
| `execution.finished` | `_terminal_side_effects` | `{execution_id, agent_name, status, triggered_by, duration_ms}` | yes |
| `ask.created` | operator-queue item creation | `{item_id, agent_name, type}` | contract only |
| `attention.raised` | attention events | `{agent_name, kind}` | contract only |

**Delivery**: `POST <events.path>` with body
`{"version":1,"id":"<uuid>","type":"…","occurred_at":"<ISO-Z>","data":{…}}` and
headers `X-Trinity-Event`, `X-Trinity-Delivery` (= id),
`X-Trinity-Timestamp` (unix seconds) and
`X-Trinity-Signature: v1=<hex HMAC-SHA256(event_key, "<timestamp>.<body>")>`
where `event_key = HMAC-SHA256(token, "trinity-addon-events-v1")`. The add-on
should reject a timestamp more than 300 s old and a repeated delivery id.

**Never blocking**: `publish()` is synchronous, O(subscribers), does no I/O and
never raises. Each subscribed add-on has a bounded in-process queue (500); when
full the **oldest** event is dropped and counted. One delivery worker per
add-on per backend process sends in order; a failure (network, timeout, 5xx,
429) is retried 3 times with 1 s / 4 s / 15 s backoff, then dropped and
counted; a 4xx other than 429 is not retried. 5 s timeout per attempt.
Counters (`delivered`, `failed`, `dropped`, `last_error`) are shown in
Settings › Add-ons.

**Semantics**: at-most-once per attempt chain, best-effort, **not durable** —
a backend restart loses queued events. Each backend worker publishes the events
that happen in it, so there is no duplicate fan-out across workers and no
leader lease is needed. An add-on that needs completeness reconciles from
`/api/audit-log` (the event stream is the low-latency path, the audit log is
the record). Deliveries are not themselves audited (that would recurse).

## e. Policy hooks (inbound to the add-on, synchronous)

Site catalogue:

| Site | Asked when | `subject` | Security site | Wired |
|---|---|---|---|---|
| `agent.start` | `start_agent_internal`, before any recreate or start, skipped when the container is already running (that start is a no-op). Not consulted at agent **creation** (`crud._create_agent_container` starts the first container itself) — a gap to close in a follow-up | `{agent_name, image, container_exists, owner}` | yes | yes |
| `channel.outbound` | `ProactiveMessageService.send_message`, before channel resolution | `{agent_name, channel, recipient_domain, text_length}` — never the text or the full address | no | yes |
| `execution.dispatch` | before a task is dispatched to an agent | `{agent_name, triggered_by, source_agent_name}` | yes | contract only |
| `credentials.inject` | before credentials are written into a container | `{agent_name, credential_names}` | yes | contract only |

**Request**: `POST <hook.path>`
`{"version":1,"site":"agent.start","request_id":"<uuid>","subject":{…}}`.
**Answer**: `{"decision":"allow"|"deny"|"annotate","reason"?:str (≤300),
"annotations"?:{str:str} (≤10)}`. `annotate` means allow and record the
annotations in the audit row.

**Evaluation**: `addon_policy.evaluate(site, subject)` asks every enabled
add-on subscribed to the site, in id order, each within its own
`timeout_ms` (≤ 3000). The first `deny` wins and stops the chain. Error,
timeout, invalid answer → the hook's **effective failure mode**:
admin override if set, otherwise `fail_closed` on a security site whatever
the manifest says, otherwise the manifest's `failure_mode`. An admin may set
`fail_open` on a security site explicitly (audited); it is shown in red.
`evaluate` on a site with no subscribers returns `allow` without I/O; on a
site that is not wired it returns `no_hook_site` (callers that are not wired
do not call it; the value exists so a test or a future caller can tell
"nothing listens" from "nothing could listen").

**Enforcement mode** (per hook, chosen by the admin at approval, never by
the manifest): `observe` (the default for every new approval) or `enforce`.
An observe hook is asked exactly like an enforced one but never blocks: a
`deny`, error or timeout is allowed whatever the failure mode, the audit row
carries `mode: "observe", enforced: false`, the decision returns it in
`observed` with an `<addon>.observed` annotation, and Settings › Add-ons
counts it per hook (`would_deny`, `errors`, last reason and agent; per
backend process, like the event counters). An observe deny does not stop the
chain, so an enforced hook after it is still asked. The modes are stored in
the grant and covered by its fingerprint
(`addon_registry_state.grant_fingerprint`): a mode that was not approved,
or a grant from before modes existed, reads `approval_stale` until an admin
approves again. Add-ons without hooks keep their plain fingerprint.

**Effect at each wired site**:
- `agent.start` enforced deny → HTTP 403 `{"code":"addon_policy_denied","addon":"<id>","site":"agent.start","reason":…}`; nothing has been started or recreated. An allowed start returns `addon_policy: {annotations, observed}` in its result when a hook had anything to say (null otherwise).
- `channel.outbound` enforced deny → `DeliveryResult(success=False, error="refused by add-on <id>: <reason>")`; nothing is sent.

**Audit**: every `deny`, every failure (with the mode applied) and every
`annotate` → `authorization` / `addon_policy_decision`
`{site, decision, reason, mode, enforced?, failure_mode?, annotations?}` with the add-on id.
`agent.start` allows are audited too (low volume, high value); `channel.outbound`
allows are counted only.

**Threats**: an enforced hook add-on is in the path of agent starts — an outage of a
fail-closed add-on stops starts (an observe hook only adds its timeout). That is the intended trade, and the admin
can disable the add-on (one click, audited) to recover. A malicious add-on
can deny (availability) but cannot change what is started: hooks have no
mutate decision.

## f. Agent-facing tools

- **Contract**: `agent_tools[]` in the manifest. Trinity exposes them through
  two MCP tools in `src/mcp-server/src/tools/addon_tools.ts`:
  `list_addon_tools` and `call_addon_tool(addon, tool, arguments)`, backed by
  `GET /api/addon-tools` and `POST /api/addon-tools/{addon}/{tool}`.
- **Who may call**: an agent principal (an agent-scoped key) only; a person
  uses the add-on's own page. Only enabled add-ons are listed or callable.
- **Permissions**: the arguments are validated against `input_schema` before
  anything is sent; the add-on receives `X-Trinity-Agent: <name>` (verified by
  Trinity from the key, not supplied by the agent) and `X-Trinity-Actor:
  agent:<name>`, and makes its own per-agent decision (an allowlist, an
  approval). Per-agent tool access profiles do not list add-on tools in this
  release (their catalogue is Trinity's own send tools); the add-on's own
  per-agent decision is the gate, and an admin can disable the add-on.
- **Answer**: `{"ok": bool, "result"?: any JSON (≤ 256 KiB), "error"?: str}`,
  relayed to the agent. Audited as `mcp_operation` / `addon_tool_call`
  `{addon, tool, ok, status}` with `actor_agent_name` (argument values are
  not audited).

## g. Reports and health contributions

- **Reports**: `POST /api/addon-api/v1/reports` (scope `reports.publish`)
  `{"agent_name", "report_type", "title", "payload", "display_hint"?}` →
  `report_service.create_report(user_id=None)`, so the report appears in the
  agent's Reports tab and the fleet Reports page like an agent's own, with
  `report_type` prefixed `addon.<id>.` so its origin is visible. The agent
  must exist (404 otherwise); the payload cap is the reports cap.
- **Compliance / health**: the `compliance` member of the health answer (a)
  is what Trinity shows as the add-on's compliance status; it needs no extra
  endpoint.

## h. Platform controls

- `POST /api/addon-api/v1/emergency-stop` (scope `platform.emergency_stop`)
  `{"reason": str (1–300), "system_prefix"?: str}` runs the same core as the
  admin `POST /api/ops/emergency-stop`: pauses enabled schedules and stops
  every running non-system agent. Audited as `system` / `emergency_stop`
  with `actor_external_id="addon:<id>"` and the reason. One call per 60 s per
  add-on (429 otherwise). There is deliberately **no** inbound resume: lifting a
  stop is a human decision in Trinity.

## Determinity mapping

| Determinity part | Hook | Status |
|---|---|---|
| Attestation (control probes + reports) | **a** health (`compliance` from the latest attestation) + **g** reports (attestation summary per agent) | implemented in the Determinity panel |
| Credential gateway (named allow-listed actions, approvals) | **f** agent tools (gateway actions as add-on tools) + **e** `credentials.inject` (contract only) | tools: contract mapped, the gateway keeps its own client in agents for now; hook: contract only |
| Egress proxy (observe / enforce) | **d** events (`audit.recorded` consumer, kept in its audit chain) + **e** `channel.outbound` (optional) | events consumer implemented; outbound hook not used |
| Kill switch / panic | **h** emergency stop (panic also calls Trinity's emergency stop; the host-side panic still runs) | implemented |
| Hardened agent image | **e** `agent.start` (image must match an allowed image profile) | implemented |
| Panel | **c** nav page, panels, settings, actions, and a per-agent attestation panel | v1 already; manifest moved to v2 (`--manifest-version 1` for a Trinity without this framework) |

## Files

Backend: `models.py` (manifest v2 models), `services/addon_service.py`
(registry, proxy), `services/addon_registry_state.py` (grants, fingerprint,
compatibility, health cache), `services/addon_identity.py` (derived keys,
inbound dependency), `services/addon_events.py` (queue + delivery),
`services/addon_policy.py` (site catalogue, evaluation), `routers/addons.py`
(admin), `routers/addon_api.py` (add-on principal), `routers/addon_tools.py`
(agent principal). MCP: `src/mcp-server/src/tools/addon_tools.ts`. Frontend:
`stores/addons.js`, `utils/addons.js`, `components/settings/AddonsPanel.vue`,
`components/addons/AgentAddonPanels.vue`, `views/AgentDetail.vue`.
Tests: `tests/unit/test_addon_framework_*.py`, `src/frontend/tests/unit/addonFramework*.spec.js`.
