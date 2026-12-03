# Channel Completion Report-Back (ent#224 Slack · ent#265 Telegram)

## Overview

A long-running or **delegated** task whose work started from a channel reports
its terminal — success AND failure — back to the originating chat/thread. The
trigger side always worked; the completion side died silently: a user asks
agent A in Slack/Telegram, A delegates to B (or kicks off background /task
work), B finishes, and nobody tells the user.

Everything is a JOIN of shipped parts: the `source_channel*` destination
columns (ent#117), the #1578 CAS-won terminal chokepoints, `effect_guard`
(#1084) for at-most-once, the ent#223 Slack consent flag, and each channel's
existing send primitive. One service owns it:
`src/backend/services/channel_completion_report.py`.

This doc also pays the ent#224 documentation debt (#1763 shipped the Slack leg
with no flow doc) and records the ent#265 design decisions (D0–D10).

## User Story

> In Telegram I ask my orchestrator to research something. It fans the work to
> a worker agent and answers "on it". Twenty minutes later the worker finishes
> — and a ✅ completion note appears in my chat, threaded to my original
> message, sent by the same bot I talked to. If the worker fails, I get an
> honest ⚠️ instead of silence.

## The no-double-post rule (load-bearing — never weaken)

A direct channel turn is synchronous: the adapter already replies inline, and
the execution is recorded with `triggered_by` == the channel name. Reporting on
those would duplicate every normal channel reply. So the reporter fires ONLY
when the execution *inherited* its channel context, i.e. `triggered_by` ∉
`INLINE_CHANNEL_TRIGGERS` (`slack`/`telegram`/`whatsapp`/`public`). That single
condition keeps a customer workspace/chat from being spammed.

`public` joined the set in ent#457 and is the one entry that does not name a
channel adapter. A Workspace turn is synchronous in the same way — `portal_chat`
persists the assistant reply itself — so without it every chat message would be
followed by a duplicate "Finished". Public links and x402 share `triggered_by:
"public"` and lose nothing: they stamp no `source_channel_chat_id`
(`routers/public.py` writes `triggered_by` and `source_user_email` only), so
they never reach this gate at all.

A Workspace **room** turn is the other synchronous surface — `_wake_agent`
posts the reply into the room itself — and since #2792 it DOES carry a
destination (`source_channel_chat_id = room_id`). It is kept out of this leg by
its channel value rather than by this set: the stamp is `config.ROOM_SOURCE_CHANNEL
= "room"`, which has no entry in `_CHANNEL_RESOLVERS`, so `report_completion`
returns at the "channel without a delivery leg" check for the turn **and** for
every child that inherits the stamp — no session lookup, no log. Routing rooms
through `"portal"` was rejected because `_resolve_portal` reads the chat id as
a portal SESSION and the voice-reply route promises a speaker control rooms do
not have. A room delivery leg, if wanted, is a deliberate `_resolve_room` entry
in the map (`tests/unit/test_2792_room_work_chat_id.py` pins the absence with a
spy over every existing resolver).

## Entry Points

| Entry | Where | Notes |
|-------|-------|-------|
| `apply_result` success branch | `services/task_execution_service.py` (~1965) | CAS-won only |
| `apply_result` failure branch | `services/task_execution_service.py` (~2072) | **ent#265 D3** — previously emitted the #1578 event but never the report; the path agent-reported failure envelopes take (HTTP-error terminals, async #1083 callbacks). CANCELLED envelopes (#679) report too |
| `_write_terminal_and_gate` | `services/task_execution_service.py` (~890) | timeout / budget / crash / inline circuit-open class |
| `apply_task_result` (pull sink) | `services/pull_coordination_service.py` | CAS-won only (#3114) |
| MCP `chat_with_agent` / `chat_with_<agent>` (#3232) | `src/mcp-server/src/tools/chat.ts::resolveReportBack` | not a terminal — where a delegated child's `parent_execution_id` comes from; async dispatches send the caller's turn by default. See [below](#how-an-mcp-delegation-carries-the-parent-3232) |

Every terminal above calls `spawn_completion_report(...)` (the MCP row is not a
terminal) — fire-and-forget with a
strong-ref task set (the #1083 GC footgun), never-raise, CAS-won-gated by the
caller.

## How an MCP delegation carries the parent (#3232)

The terminals above report only for a child row that inherited a channel
context, and a row inherits only when its `/task` request names a
`parent_execution_id`. For agent-to-agent delegation that request is built by
the MCP server's `chat_with_agent` and every dedicated `chat_with_<agent>` tool
(`src/mcp-server/src/tools/chat.ts::runAgentChat`). Before #3232 neither sent
the field: `chat_with_agent` dropped the argument and the dedicated tools never
declared it, so a delegation from a Slack, Telegram or Workspace turn never
reported back.

`resolveReportBack` decides once per call. "Default" below means: no
`execution_id` passed, and the platform's `X-Trinity-Execution-Id` header
(#2392) names a real turn (not `manual`, not absent).

| Route | Default (nothing typed) | Typed id | Typed `manual` |
|---|---|---|---|
| `parallel=true, async=true` (another agent, or a self-task **without** `inject_result`) | **parent = header turn**; result `report_back: requested` + an informational note | parent = header turn if present, else the typed id (if well-formed); `report_back` fields | **opt-out**: no parent, no fields |
| `parallel=true, async=true`, self-task **with** `inject_result=true` | no parent, no fields (the agent already named a destination) | as above | no parent, no fields |
| #946 pull-routed sequential (flag ON, agent scope, non-self; always an async receipt) | **parent = header turn**; `requested` + note | as above | opt-out |
| `parallel=true`, sync | no parent, no fields (sync stays opt-in) | as above | no parent, no fields |
| sequential `/chat` (#3295) — the parent never travels in the `/chat` body; it goes out through `POST …/executions/{id}/report-back` **only when the call ends in a `queued_timeout` receipt** (the MCP server's 25 s abort, a 409 in-flight replay, or the backend's own 504) | receipt: **arm with the header turn**; `requested` + the default note (or `off`/`not_armed` if the backend refused). Inline reply or `agent_busy`: nothing armed, no fields | receipt: arm with the header turn if present, else the typed id; `requested`. Inline reply: `off`/`answered_inline` + note. `agent_busy`: `off`/`not_armed`, no note | **opt-out**: nothing armed, no fields |
| any `/task` route, no header (agent image older than #2392) or header `manual` | no parent, no fields | typed id forwarded if well-formed (no header), or nothing with `off`/`manual_session` (header `manual`) | no parent, no fields |
| any route, `MCP_REPORT_BACK_ENABLED=false` | no parent, **no fields** (receipts byte-identical to pre-#3232) | no parent; `off`/`disabled` | no parent, no fields |

- **Header first.** When both a header turn and a typed id exist, the header
  goes: a resumed session can copy a stale id out of its history, and the
  header names the turn actually being served (`resolveExecutionId`, the house
  rule). The header is not a trust boundary; `_inherited_channel_context`'s
  provenance guard still decides every inheritance.
- **`callerTurn` is separate.** The `X-Trinity-Execution-Id` the MCP server
  forwards to the backend (read by the skill gate and pull-mode refusals) is
  computed as before; a typed `manual` opt-out never clears it.
- **Not in the idempotency key.** The parent does not change the
  `Idempotency-Key` (Invariant #18), so the same text from a later turn within
  24 h replays the first run, which reports to the first turn's thread (#3296).
- **Sequential `/chat` is armed after the fact (#3295).** `ChatMessageRequest`
  still has no parent field and the `/chat` row is still created without
  `source_channel*`. The MCP server asks for the report only at the moment it
  knows the caller is NOT getting the reply — when it hands back a
  `queued_timeout` receipt — by calling
  `POST /api/agents/{name}/executions/{execution_id}/report-back` with the
  caller's turn. See [below](#how-a-sequential-chat-call-is-armed-3295). A call
  that answers inline is never armed, so it can never post a second "done".

Copy-paste example, from an agent serving a Slack thread — no argument needed:

```
chat_with_agent(agent_name="research-bot", message="Compile the Q3 report", parallel=true, async=true)
→ {"status": "accepted", "execution_id": "…", "message": "Accepted by 'research-bot' as … ",
   "report_back": "requested", "report_back_note": "Report-back is on by default: …"}
```

When `research-bot` finishes (or fails), its note lands in the thread. To keep
a call quiet, pass `execution_id="manual"`.

**Chains post once per async hop.** A (Slack turn) → B async: B's row
inherits. B → C async: the header is B's turn, B's row carries the inherited
context, and the guard's agent arm passes, so C inherits too. The thread gets
B's note (often "handed to C") and later C's note. B can pass
`execution_id="manual"` to stay quiet.

**Inherited context is for this report only.** `POST /api/agents/{name}/voice-reply`
(`routers/agents.py::send_voice_reply_endpoint`) has no proactive-consent check,
so it refuses a delegated child — a row whose `source_channel_agent` is set —
with `reason="delegated_turn"` before any channel branch (#3232). A direct
channel turn still delivers.

## How a sequential `/chat` call is armed (#3295)

A sequential `chat_with_agent` (`parallel=false`) is served by `POST /chat`,
whose caller normally gets the reply inline and relays it. Stamping the
destination at row creation, as `/task` does, would therefore double-post on
every call that answers in time — and on a pull pilot the sink reports at the
terminal *before* the waiting handler returns the reply, so no "is the caller
still waiting" check on the backend can tell the two apart (and
`request.is_disconnected()` reads `False` behind the app's two
`@app.middleware("http")` wrappers, so an aborted caller is invisible there).

The one party that knows whether the caller got the reply is the MCP server,
at the moment it builds a receipt. So:

1. `resolveReportBack` treats the `chat` route like the async routes — default
   on from the platform turn header, typed id held to the header's format,
   `manual` opts out, `MCP_REPORT_BACK_ENABLED=false` sends nothing — but the
   parent stays out of the `/chat` body.
2. `runAgentChat`'s sequential branch, on a `queued_timeout` receipt (its own
   abort at `MCP_CHAT_TIMEOUT_MS`, a 409 in-flight replay, or — new in #3295 —
   the backend's own 504 after a pull pilot's wait, recovered through the same
   execution lookup), calls `client.armChatReportBack(agent, execution_id,
   parent)` → `POST /api/agents/{name}/executions/{execution_id}/report-back`
   `{parent_execution_id}`. Own deadline (`MCP_REPORT_BACK_ARM_TIMEOUT_MS`,
   default 2 s), never throws. Only an explicit refusal (4xx, or 200
   `armed: false`) turns the result to `off`/`not_armed`; a timeout or network
   error keeps `requested`, because the backend may well have processed the arm
   and the note already says requested is not a guarantee.
3. `chat_execution_service.arm_chat_report_back` admits only the row's own
   **dispatcher** (an agent key must be `source_agent_name`; a person must be
   `source_user_id`; connector keys 403; any other row is one uniform 404), only a `/chat` row (`triggered_by` ∈
   `agent`/`mcp`/`chat` — an inbound channel turn is answered by the adapter),
   and inherits the destination through the unchanged
   `_inherited_channel_context` (ent#265 provenance + ent#457 parent-running).
   The stamp is ent#498's `stamp_execution_channel_context` (`WHERE
   source_channel IS NULL` — add-only, so a retried arm is idempotent). It then
   re-reads the row and, if it already reached a terminal, spawns the report
   itself.
4. The push `/chat` terminals (`_finalize_chat_success`, `_finalize_http_failure`,
   `_finalize_budget_exhausted`, and the pull path's `ResumeLockBusy` write)
   now call `spawn_completion_report` on a CAS-won write — a no-op for an
   unstamped row. The pull sink already did.

**Exactly once without a RETURNING write.** `report_completion` reads the row
fresh and `effect_guard` keys on the destination, so every interleaving of
stamp and terminal delivers once: terminal first → its spawn finds no
destination, the arm's re-read sees the terminal and spawns; stamp first → the
arm spawns nothing on a running row, the terminal's spawn finds the stamp;
both spawn → the second is a replay. Pinned by
`tests/unit/test_3295_chat_report_back.py` with the real reporter and guard.

Known limits: an arm that never reaches the backend (lost request) leaves the
receipt saying `requested` with nothing posted — the same best-effort standing
as every other delivery here; a backend restart mid-turn (F7). The MCP log line
is `[Report-Back #3295] <caller> -> <target> execution_id=… parent=… armed=…`.

### Debugging: no note arrived

1. **MCP server log** — find the `[Report-Back #3232] <caller> -> <target> …`
   line for the call. `arm=none` / `arm=opt_out` / `parent=none` means no parent
   was sent (check `route=`, `caller_turn=`, and `report_back=off:<reason>`).
2. **Child row** — `schedule_executions.source_channel*` on the child. Empty
   with a parent sent means the backend refused inheritance.
3. **Backend log** — the `[ent#265]` / `[ent#457]` provenance and liveness
   refusal lines (wrong owner, parent not `running`), then the `[ent#224]`
   report or suppression lines at the child's terminal.
4. **Consent and binding** — Slack `allow_proactive`, the Telegram group's
   "Completion reports" toggle, a missing binding or bot token. Kill switch:
   the MCP server's startup line `Delegation report-back (#3232): OFF`.

## The D0 fix — inherited context is persisted at row creation

**The bug that shipped ent#224 dead on its flagship path:** `run_async_task`
threaded `_inherited_channel_context(request)` into
`execute_task(source_channel=…)`, but `execute_task` writes channel columns
ONLY in its `if not execution_id:` creation branch — and the /task path always
pre-creates the row. The args were dead; every delegated row carried NULL
channel context at terminal time. The 224 test suite fabricated rows with
`SimpleNamespace` and never drove the write path, so it stayed green
(`docs/memory/learnings.md` 2026-07-31).

**Fix (`services/chat_execution_service.py`):**
`create_task_execution_and_activities` — the single row-creation point BOTH the
async and sync /task branches route through (the `_dispatch_async`/
`_dispatch_sync` fork happens after creation) — resolves
`_inherited_channel_context` and passes all four values into
`db.create_task_execution`: `source_channel`, `source_channel_chat_id`,
`source_channel_thread`, `source_channel_agent`. The dead threading in
`run_async_task` was removed (`execute_task` keeps its channel params —
`message_router` uses them for direct turns; that creation branch passes
`source_channel_agent=None`, so direct rows stay NULL by design).

**Provenance guard (security):** `db.get_execution(parent_id)` is a global
lookup, and inheriting hands the child's terminal an outbound destination
(someone else's chat) plus the bot token that reaches it — so the caller must
own the parent context. Arms, selected by the **authenticated principal**:

| Principal | Requirement |
|-----------|-------------|
| agent-scoped key (`current_user.agent_name`) | must BE the parent's executing agent |
| human (JWT / user-scoped key) | must be the parent agent's OWNER (`can_user_share_agent`) or admin |
| connector key (`connector_agent`) | never inherits (consumption-only, ent#46) |

Failure → no inheritance, info log — fail-open to no-context, never to someone
else's chat.

Two properties are load-bearing and must survive refactors:

1. **Arm selection is on the principal, never the raw `X-Source-Agent`
   header.** The SELF-EXEC-001 spoof guard in `derive_source_and_trigger` only
   fires when `current_user.agent_name` is set, so for a human caller that
   header is unvalidated client input (`routers/chat.py` documents the same trap
   for the resume-session IDOR). A header-selected agent arm is satisfiable by
   naming the parent's own agent — which the row itself tells you — collapsing
   the human arm to a no-op. The header is logged, never trusted.
2. **The human arm is owner-or-admin, not any accessor.** Posting into a channel
   chat is a proactive-send capability; every other proactive surface is
   owner-gated (`OwnedAgentByName` for group sends) or per-recipient-consented
   (#321). A share recipient can already read the owner's execution ids
   (`GET /api/executions` is accessor-scoped), so an accessor arm would let them
   push a report into the owner's Telegram DM or group.

## Identity — the binding agent (D1, Option A)

`schedule_executions.source_channel_agent` = "the agent whose channel binding
owns this context": written only at the D0 creation point as
`parent.source_channel_agent or parent.agent_name`, and only when the parent
actually has `source_channel` (never a dangling pointer on a channel-less
child). Transitive across A→B→C — the leaf row carries the ROOT binding agent.
NULL (direct/legacy rows) ⇒ the reporter falls back to `row.agent_name` —
byte-identical pre-#265 behavior.

The reporter resolves `binding_agent = row.source_channel_agent or
row.agent_name` and evaluates **consent + bot token against `binding_agent`
for BOTH channels** — the bot the user actually addressed delivers. On
Telegram this is a platform constraint, not a preference: a bot cannot DM a
user who never messaged it, so only the originating agent's bot CAN deliver
the flagship delegated-DM report.

**Slack behavior changes (D1b, both directions intentional):** *widening* —
delegated reports now deliver via binding agent A's consent even when worker B
is unbound to the channel (previously suppressed); *narrowing* — a channel that
consented to worker B but not to originating A now suppresses A→B delegation
reports (the user addressed A). Slack's displayed identity stays
`username=row.agent_name` (the EXECUTING agent — attribution unchanged).

**Attribution on Telegram (D1c):** no per-message sender name exists, so when
`binding_agent != agent_name` the head line names the worker:
`✅ Task finished — {agent_name}`.

**Rejected alternatives (recorded for the future provenance model):**
- *(B) reverse chat→binding lookup at report time* — ambiguous with multiple
  bots per chat, needs a new indexed reverse lookup + tiebreak, breaks at ≥2
  hops and on tenant hygiene (global scan across other owners' bindings).
- *(C) strict Slack-mirror (consent on the executing agent)* — suppresses the
  flagship delegated-DM case; fails AC#3.
- *(D) persist `parent_execution_id` + walk to the root at report time* —
  couples delivery to parent-row retention (90-day sweep + #1449 scrub) and
  chain length; the denormalized copy-down matches the `source_channel*`
  pattern it rides beside.
- *reuse `source_agent_name`* — records the DIRECT caller; breaks at ≥2 hops
  and conflates "who called me" with "whose binding delivers".
- *immutable id instead of name* — the codebase is name-keyed with a 17-table
  rename cascade as the house pattern; `AgentRef("schedule_executions",
  "source_channel_agent", KEEP)` covers rename (D1a), purge requires the
  180-day soft-delete window while executions live ≤~2h.

## Delivery — resolver dispatch map (D10)

`_CHANNEL_RESOLVERS = {"slack": _resolve_slack, "telegram": _resolve_telegram,
"portal": _resolve_portal}`; `SUPPORTED_CHANNELS` derives from the keys, so a
WhatsApp leg is one added entry. A resolver does consent + destination + token resolution and returns an
async deliver closure (or `None` = suppress, already logged). The shared block
then runs `effect_guard` and the send inside it.

### Slack (`_resolve_slack`)

Consent: ent#223 channel-binding `allow_proactive` looked up for
`binding_agent`; no binding / no consent → suppress (info log). Token:
`db.get_slack_workspace_bot_token(team_id)`. Send:
`slack_service.send_message_detailed(..., username=executing_agent,
thread_ts=thread)`.

### Telegram (`_resolve_telegram`)

Destination discrimination is deterministic (group configs exist only for
group chats, negative ids; DM chat links key on positive user ids — the
ordered check is belt+braces):

1. `db.get_telegram_group_config(binding.id, chat_id)` exists → **group**:
   require `is_active` AND `allow_proactive`
   (`telegram_group_configs.allow_proactive INTEGER DEFAULT 1` — allow for
   existing AND new groups; the ent#223 "don't break existing sends" split
   rationale does not transfer here, and a new-groups-deny default would make
   the flagship @mention-delegation silently dead in every new group). Opt-out
   mute via the **"Completion reports"** checkbox in `TelegramChannelPanel.vue`
   (label names only what the flag governs today — F2).
2. else `db.get_telegram_chat_link(binding.id, chat_id)` exists → **DM**:
   consent-by-construction — the user personally cold-started this bot;
   Telegram's own cold-DM prohibition makes false positives impossible at the
   transport, and a block surfaces as a 403 the send handles gracefully.
   Deliberately NOT gated on `agent_sharing.allow_proactive` (#321): that flag
   cannot distinguish "explicitly revoked" from "never opted in" (default 0) —
   honoring it would kill the flagship case for every verified shared user.
   The two DM consent regimes (user-initiated work here vs agent-initiated
   outreach #321) are documented in requirements §15.1h.
3. else → suppress + info log (unknown destination; mirrors Slack's
   unbound-channel suppression — never fire a send destined to fail).

Consent writes are human-only: the `allow_proactive` arm of
`PUT /api/agents/{name}/telegram/groups/{id}` calls `assert_person` (only a
signed-in session or the person's own `user` key passes; every machine
principal is refused — ent#223's grant-vs-use line); `trigger_mode`/welcome
updates stay agent-callable.

**Rendering (D5):** `html.escape(summary, quote=False)` BEFORE
`TelegramAdapter().format_response` (`_markdown_to_html` escapes nothing;
unescaped `<class 'ValueError'>` trips "can't parse entities" and the
strip-HTML fallback then DELETES the substring), then re-cap the CONVERTED
string at 4096 (entity expansion can push 2800 source chars past the hard cap,
and "message too long" is a 400 the parse-fallback does not catch → silent
loss). The adapter's parse-failure fallback stays the last-resort net.

**Threading (D6):** `source_channel_thread` = the triggering `message_id`;
passed as `reply_to_message_id` when present and numeric (`thread.isdigit()` —
the `int()` cast in `_send_message` sits outside its try). DMs anchor too;
`allow_sending_without_reply: True` makes a deleted original safe.

### Workspace (`_resolve_portal`, ent#457)

The surface that had the contract stamped on it and no leg to walk on: #2157
marks portal executions with `source_channel = "portal"` but that stamp names a
SURFACE, not a delivery destination, so every portal row died at
`report_completion`'s `if not source_channel_chat_id` gate. `chat_id` is the
portal session id, stamped at both turn-creation sites.

**Consent is by construction, not by flag.** Slack consults ent#223's
`allow_proactive` on the channel binding and Telegram consults ent#265's on the
group config, because both can deliver into a room holding people who never
asked. A portal session belongs to exactly one client, so there is no third
party to protect and no flag to look up — delivering into a person's own
conversation with the agent they are talking to is what the conversation is
for. That is *why* the recipient is read from the SESSION ROW rather than from
the execution's stamp: a stamp is a string that rode an inheritance chain, and
the session row is the platform's own record of whose chat this is.

Suppressed (info-logged, never raised) when the session no longer exists or
carries no client email.

**Delivery is a persisted assistant message**, filed under `session.agent_name`
— so a delegated child executing as a different agent files under the agent the
client is actually talking to, and `_portal_body` names the executing agent in
the text rather than silently attributing its work. Failure is stated
("Didn't finish — <status>"), never a silent vanish, and success detail is capped at
`_MAX_REPORT_CHARS`.

**An approval's run (trinity-enterprise#1437).** The turn an owner's approval starts
(`approved_action`) carries no channel stamp — a stamp would rate it as the shared
person it serves — so it never reaches this leg through `report_completion`.
`approver_run_service` names the chat itself and posts through
`deliver_to_workspace_chat`, which first checks the chat is that agent's and that
person's own (`get_portal_session(chat_id, agent, email)`), then writes through
`_resolve_portal` (same recipient check, body, marker, in-flight wait and session
touch; `body=` carries the caller's own words). The caller keeps it once with its own
claim, not `effect_guard`: there is no stamped row to key it on.

**A failure never posts the row's error (#4482)** — on any leg (Workspace, Slack,
Telegram). The error is the operator's diagnosis: the subscription walk trail names
subscriptions and the auth message carries operator guidance. `person_safe_failure`
maps it to a fixed sentence — cancelled, usage limit (the walk trail
` Tried: …;` only; provider wordings such as "rate limit" or `403` also appear in an
agent's own failed tool calls), timeout, or generic. A failed refusal check falls back
to the generic sentence, never to the raw text. An agent's turn refusal (ent#926) is the one text
passed through; the trail is checked first, so a refusal carrying a trail reads as usage limit.
The raw error stays on the execution row; the pool-exhausted operator alert also carries it.
An owner's Slack or Telegram ops channel gets the fixed sentence too, and reads the detail
on the execution row. The same sentence is what the agent sees when the report is replayed
into its next turn. A room's "could not respond" system line uses the same helper
(`shared_sessions/service.py::_wake_agent`). Messages posted before #4482 keep their
original text.

No new transport, and no history poll of its own — the open thread **rides the
shell's 20s tick** (trinity#3439). Before #3439 this paragraph said, honestly,
that a client sitting on the thread saw the report at their next reload or
thread switch: `PortalConversation.vue` loaded history on mount and on an
agent/session change only, and the 20s tick in `views/Portal.vue` refreshed the
sidebar's rows but not the open transcript — the badge lit on the chat the
person was reading while the chat itself did not change. Now the conversation
watches its OWN row in the thread list the shell already hands it
(`message_count|last_message_at`), reads the newest rows when it moves, appends
the ones it has not seen (by id — the same `reconcileTail` the ent#747 ask-result
poll rides), and asks the shell to mark the thread read because the person is
looking at it. AC #7's "degrades to poll" holds by construction again. The
deliver closure also calls `touch_portal_session(...,
added=1)` — every other writer of a portal message does, and `last_message_at`
is what orders the sidebar; a report filed into a thread that never moved is a
notification pointing at the middle of a list, which is the same silence this
contract exists to end.

## At-most-once (D9 — the dedup-disarm pin)

`effect_guard("channel_completion_report", {channel, chat_id, thread},
execution_id=eid, agent_name=row.agent_name)` — identity is the resolved
destination only, never the generated body (#1084).

**CRITICAL:** the guard's `agent_name` is ALWAYS the EXECUTING agent
(`row.agent_name`), never `binding_agent` —
`resolve_and_validate_execution` fail-opens on an agent/row mismatch (returns
None → dedup silently DISABLED) for exactly the delegated rows this feature
exists for. Pinned by `test_telegram_replay_does_not_repost`, which runs the
REAL guard with `source_channel_agent != agent_name`.

Failed send (D4): `_send_message` → None ⇒ warn + `return False` INSIDE the
guard — the claim completes with an empty snapshot. At-most-once bias; never
blind-retry an ambiguous send (duplicate-message class).

Sanitize-before-truncate: `_summarize` credential-sanitises over a 2× window
before the 2800-char cap (the #1578 emit-chokepoint rule — every egress
surface).

## Chokepoint coverage & known v1 boundaries

| Terminal path | Reports? | Notes |
|---------------|----------|-------|
| `apply_result` success (inline sync + #1083 async callback) | ✅ | both converge here |
| `apply_result` failure/cancel | ✅ | ent#265 D3 |
| `_write_terminal_and_gate` (timeout/budget/crash) | ✅ | shipped with ent#224 |
| Lease-reaper `LEASE_EXPIRED` | ❌ v1 | |
| Bulk watchdog sweeps | ❌ v1 | |
| Pull sink (`apply_task_result`) | ✅ | #3114 — `pull_coordination_service` spawns the report |
| Push `/chat` finalizers (`_finalize_chat_success` / `_finalize_http_failure` / `_finalize_budget_exhausted`) + the pull path's `ResumeLockBusy` write | ✅ | #3295 — CAS-won only; a no-op unless the row was armed through `POST …/executions/{id}/report-back` |
| Backend-shutdown terminal / cleanup stale-execution and stale-slot sweeps | ❌ | write `failed` with no report, so a hung or orphaned child fails silently (follow-up) |
| Operator-terminate cancel (Path B) | ❌ v1 | writes CANCELLED before `apply_result` |
| `fan_out` children (MCP `fan_out`, `POST /api/agents/{name}/fan-out`) | ❌ | `FanOutRequest` has no parent field and `fan_out_service` creates its rows without `source_channel*`, so nothing is inherited (#3232, follow-up) |
| Approved run of a delegated `/task` that needed a skill-gate approval | ❌ | the gate (`skill_gate_service.enforce` in `dispatch_parallel_task`) fires before `create_task_execution_and_activities`, so nothing is inherited, and `skill_gate_service._dispatch_approved` re-creates the run from the frozen dispatch, which carries no `source_channel*` (follow-up) |

Other recorded limits: a restart mid-inline-turn loses the inline reply and
reports nothing (F7); a late token-gated FAILED→SUCCESS resurrection replays
the guard — the corrective ✅ is never sent (correct at-most-once, D4/L5);
fan-out children carry no inherited conversation today (row above); were they
to, fan-out = ONE report per child execution (per-execution identity; no persisted
parent key to dedup on — G3, pinned by test); pre-migration rows suppress on
Telegram (NULL context, G7); forum topics not threaded (inbound never captures
`message_thread_id`); no channel-history persistence of the report (the group
session key needs the original sender, which the reporter doesn't have — D7);
no reporter-side rate caps (one post per terminal, bounded by effect_guard —
D8; the Telegram 429 ≤30s sleep is safe because the reporter only ever runs in
a fire-and-forget spawn).

## Failure modes

Every suppression path returns False with a log (info = policy, warn =
unexpected); sends fail-soft; `report_completion` never raises (outer
try/except → warn) — a reporting failure must not disturb an execution that
already completed and billed.

## Data model

- `schedule_executions.source_channel_agent TEXT` (nullable) — ent#265;
  `AgentRef(..., KEEP)` in `db/agent_cleanup.py` (rename cascades; the #772
  90-day terminal-row sweep is its retention discipline).
- `telegram_group_configs.allow_proactive INTEGER DEFAULT 1` — the DEFAULT
  fills existing rows on both backends; `get_or_create_group_config` inserts
  an explicit 1; `_row_to_group_config` reads NULL as allowed.
- Dual-track migration: SQLite `channel_report_back_columns` + Alembic
  `0031_channel_report_back` (single linear head off 0030).
- Facade: `db.create_task_execution(..., source_channel_agent=)`,
  `db.get_telegram_chat_link`, `db.update_telegram_group_config` (keyword
  passthrough — a positional append risks a silent field swap, eng M3).

## Testing

`tests/unit/test_265_telegram_completion_report.py` (41 tests, three layers):
wired-mock reporter decisions (delivery/threading/consent/suppression/
rendering/attribution/binding-agent incl. the D1b Slack-narrowing pin);
chokepoints (`apply_result` failure/success/CANCELLED spawn on CAS-win only);
real-DB (db_harness) — D0 row READ-BACK inheritance (both provenance-guard
arms, channel-less parent, two-hop transitive), REAL effect_guard replay with
`source_channel_agent != agent_name` (the dedup-disarm tripwire), fan-out
one-report-per-child, live column SELECTs through `db/tables.py`, group-config
default + facade kwargs round-trip, router PUT round-trip incl. the
agent-principal 403. Plus conscious edits in
`tests/unit/test_224_channel_completion_report.py` (unsupported-channel →
whatsapp; consent fixture keyed on binding agent) and the
`test_agent_cleanup_parity.py` locks (D1a). The read-back layer caught a real
facade passthrough gap pre-merge — see `docs/memory/learnings.md` 2026-07-31.

`tests/unit/test_ent457_portal_completion_report.py` (27) covers the Workspace
leg: the `"public"` inline-trigger addition and the proof that public links /
x402 are untouched by it; session-missing and client-less suppression; filing
under the session's agent with the executing agent named in the body when they
differ; the failure wording; the `touch_portal_session(..., added=1)` paired
write (one message, not a user+assistant pair); and the resolver's presence in
the dispatch map. `tests/unit/test_2157_portal_narration.py` gains the cases
where this supersedes that PR's stamp-only behaviour.

**Six of those drive `report_completion` itself** (review finding 8). The rest
reach `_portal_body` / `_resolve_portal` directly, or assert the review fixes by
`inspect.getsource` — which is precisely why two real defects, an unsanitized
body and a raise that released the effect claim, both survived a green suite:
nothing exercised the entry point, so nothing exercised the gate ordering, the
recipient guard and the sanitizer *together*. The end-to-end cases stub only the
two edges the module does not own (the execution row and the portal DB) and let
everything between run for real: a delegated terminal reaching the thread, a
credential-shaped failure string proven absent from what is persisted, a report
whose inherited client does not match the session's refusing before any write,
a NULL client failing closed, the inline turn still refused at the gate, and a
vanished session writing nothing. Each was verified to fail against a mutant
(sanitizer removed; recipient guard removed).

## Related Flows

- [task-completion-events.md](task-completion-events.md) — the #1578 sibling
  spawned at the same chokepoints
- [telegram-integration.md](telegram-integration.md) — inbound Telegram +
  group configs
- [slack-channel-routing.md](slack-channel-routing.md) — the ent#223 consent
  flag's home
- [effect-idempotency.md](effect-idempotency.md) — `effect_guard` (#1084)
- [task-execution-service.md](task-execution-service.md) — `apply_result` /
  `_write_terminal_and_gate`

## Revision History

- 2026-07 (ent#224, #1763): Slack leg shipped (undocumented — debt paid here)
- 2026-07-31 (ent#265): Telegram leg; D0 inheritance persistence + provenance
  guard; D1 binding-agent identity; D3 failure-applier hook; this doc
- 2026-08-24 (ent#457 AC#3): Workspace leg — `_resolve_portal`, consent by
  construction rather than by flag, delivery as a persisted assistant message
  with a paired `touch_portal_session`; `"public"` added to
  `INLINE_CHANNEL_TRIGGERS`
- 2026-09-14 (#2792): room turns stamp `source_channel="room"` + the room id;
  no resolver for the value, so rooms and their children stay out of this leg
  by construction (not via `INLINE_CHANNEL_TRIGGERS`, which would cover the
  parent only)
- 2026-10-06 (#3232): MCP delegation carries the parent —
  `resolveReportBack`, the async default and its `manual` opt-out, the
  `report_back` result fields, the `MCP_REPORT_BACK_ENABLED` kill switch, the
  debugging runbook; pull-sink row corrected (#3114)
- 2026-10-09 (#3295): a sequential `/chat` call that ends in a receipt is
  armed after the fact — `POST …/executions/{id}/report-back`,
  `arm_chat_report_back`, `chatRouteFields`, the push `/chat` terminals spawn;
  `sequential_chat` reason retired for `answered_inline` / `not_armed`
