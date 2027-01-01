# Feature: Workspace voice mode — the orb takes the conversation

> **Status**: ✅ Implemented (2026-09-07)
> **Issue**: abilityai/trinity-enterprise#534 (supersedes ent#440)
> **Requirement**: `docs/memory/requirements/runtimes.md` §29.10 · `docs/memory/requirements/public-access.md` §48.3
> **Related**: [voice-chat.md](voice-chat.md) (the real-time session itself — orb, tools, canvas verbs, session lifetime), [agent-canvas.md](agent-canvas.md) (the canvas the call draws on, and who reads it), [workspace-chat-tabs-and-titles.md](workspace-chat-tabs-and-titles.md) (the thread the call binds to), [voice-chat.md § Front doors](voice-chat.md) and `trinity#2559` (which retired the Agent Detail front door and turned it into a door into this one), ent#354 (a second realtime provider behind the same seam)

## Overview

The Workspace is where people work with agents; the real-time voice orb lived
only on Agent Detail. Ruled 2026-09-07: put the orb **inside the Workspace
conversation**, modal the way ChatGPT's voice mode is — you are either in the
chat or in the call. While the call is on the orb takes the conversation column,
the chat is visible but inert, and the agent's **canvas takes the right column**
so it can show materials while it talks. Ending the call returns you to the chat
exactly where it was, and the call's transcript is kept there.

**OSS-core by the standing ruling — deliberately ungated.** The Workspace and
everything around it is OSS (ent#356/#438/#440 record it); this consumes only
surfaces that already shipped there. Recorded explicitly because the default for
an enterprise-tracker feature is *gated unless ruled otherwise*.

**Provider-neutral by construction (ent#354).** Gemini Live is today's realtime
provider; gpt-realtime is an incubating alternative. Everything this feature
adds on the Workspace side — the start route, the persistence module, the frame
protocol the browser reads, the roster field, the pure rules — names no
provider. The provider-specific lifetime handling (compression, resumption,
`go_away`) lives inside `services/gemini_voice.py` behind the existing
`connect_and_stream` contract, so a twin can implement the same callbacks.

## Why the ent#440 loop went

ent#440 built a hands-free STT → typed-turn → TTS loop inline in the composer
and rejected porting the orb on three grounds. Two are moot under the rulings
since: "a parallel conversation" is exactly the modal model wanted here, and
"cannot authenticate a Workspace client" is only true for **external**
portal-token clients — the Workspace's audience is internal users (#78, ruled
2026-09-06), who hold the platform JWT. The third (a stateless `run_task` cannot
act as the agent) is answered by #535, which lands after this. One voice entry
point, so the loop, its pure module (`voiceConversation.js`) and its spec are
**deleted**. Hold-to-dictate (#2212) and spoken replies (#2157) stay — they are
input/output aids, not a mode.

## The shape

```
 Portal.vue (shell)
 ┌──────────────┬──────────────────────────────────┬──────────────────────────────┐
 │ PortalSidebar│ <main 40%>  PortalConversation   │  PortalVoiceCanvas (60%)     │
 │ (clicks     │   header: picker · title · [Voice]│  GET …/voice/{sid}/panel     │
 │  refused    │   tabs (inert)                    │  refetch on panel tool_result│
 │  while on)  │   status line: Listening · Esc    │  + 3 s safety poll           │
 │              │   ┌── relative ───────────────┐  │  → CanvasPanel (viewer=client)│
 │              │   │ thread   VoiceOverlay orb │  │                              │
 │              │   └───────────────────────────┘  │                              │
 │              │   composer (inert)               │                              │
 └──────────────┴──────────────────────────────────┴──────────────────────────────┘
          │ POST /api/enterprise/client-portal/agents/{name}/voice/start {portal_session_id}
          ▼
 client_portal/router.py::portal_voice_start   Depends(get_portal_principal)
   is_platform? ── no ──► 404 "Conversation not found"
   _require_roster(include_owned=True) ── miss ──► 404
   rate_limiter.enforce("portal_voice_start:{email}:{agent}", 10, 60)
   user = resolve_platform_user_unfloored(request, token)   (the WS ownership gate is by user id)
   require_interactive(user) ── an MCP key ──► 403 (a credential minter takes a session)
          ▼
 client_portal/voice.py::start_workspace_voice
   agent_on_roster ∧ get_portal_session(thread, agent, email) ── evaluated BEFORE branching → one 404
   realtime_voice_capability ── off ──► 503 with the reason
   prompt = voice_prompt_service.get_voice_system_prompt + thread context + WORKSPACE_PANEL_INSTRUCTIONS
            + canvas_context_section (main canvas, one line per block, fenced as reference, not instructions)
   voice_service.create_session(chat_session_id=None, portal_session_id, client_email,
                                workspace_mode=True, canvas_audience="operator",
                                max_duration=WORKSPACE_VOICE_MAX_DURATION)
          ▼
 back in the router: voice_auth_service.issue_voice_ticket(user, sid, origin="workspace")
   ticket store down ──► remove the new session, 503 "Voice is unavailable right now…"
   200 {voice_session_id, websocket_url, portal_session_id, max_duration_seconds,
        websocket_ticket, websocket_ticket_expires_in: 30}   Cache-Control: no-store
          ▼
 WS /ws/voice/{sid}   (routers/voice.py — no query string; trinity-enterprise#595)
   accept → first frame {type:"auth", ticket} (5 s, ≤ 1 KiB)
   consume_ticket(scope="voice:{sid}") → account re-read by id   ── fail ──► status{ended,words} + 4001
   ONLY THEN get_session ── gone ──► 4004 · assert_owns_or_admin ── not owner ──► 4003
   {type:"auth_ok"} → lease arm → provider task       (client starts the mic on auth_ok)
   on_turn → client_portal.voice.persist_voice_turn   (portal-bound sessions only)
   finally → persist_voice_call_end → {type:"saved"} → close
```

## The socket credential (trinity-enterprise#595)

The voice socket authenticates with a single-use, short-lived credential; no
session token appears in any URL. The credential is the start response's
`websocket_ticket`: minted in `portal_voice_start` after the session exists, for
the platform user that request resolved, and bound to that one call
(`scope="voice:{sid}"`, ≤ 30 s, consumed once by Redis `GETDEL`, so any worker
can take it). The composable reads it from `requestFn()`'s response — the same
`portalHttp` request whose credential the store decided (`authHeader` + the
#2261 interceptor) — and never reads a session token for the socket. It checks
that `websocket_url` is exactly `/ws/voice/{voice_session_id}` (same origin, no
query, no fragment), opens it, sends `{type:"auth", ticket}` on open, and starts
the player and mic only on `auth_ok`; `startWith` resolves `true` only when the
mic is live. Who can get one: an interactive platform session, which includes a
Workspace-only account (role `user`); an MCP key of any scope is refused (403)
and a portal-token client keeps its uniform 404. Every failed or cancelled start
— an unusable response, a refusal frame, a close with no words (1006 included),
a transport error, the 10 s connect-and-authenticate bound, a denied mic, End
pressed mid-start — resolves `false` with words on the error line and releases
what it held — except that an `ended` status arriving after `auth_ok` but
before the mic is live fails the start while keeping the socket open for the
bridge's `saved` frame (or the 5 s wait), so the thread never reloads ahead of
the close-out write; a late HTTP answer opens no socket, a late mic grant is stopped at
once, and a stale socket's events cannot touch a later call. A tab from before
this change that still puts a token in the URL is refused with "Voice was
updated. Reload this page, then start a new call."

### Testing (trinity-enterprise#595)

- `tests/unit/test_595_voice_credentials.py` — both registered start routes:
  the ticket, its expiry and `no-store`; interactive-only issuance; the
  Workspace-only account; unchanged refusals; store failures as words.
- `tests/unit/test_595_voice_transport.py` — first-frame admission on the real
  route: URL credentials, bad frames, wrong-session/surface, expired and reused
  tickets, the attach-time account re-read, the admission order, two workers.
- `tests/unit/test_595_ws_rejects_voice_ticket.py` — the real `/ws` handler
  refuses a voice or VoIP ticket before resolving anyone, and spends it.
- `src/frontend/tests/unit/useVoiceSessionAuth.spec.js` — the composable: the
  credential-free URL, the auth frame, media only after `auth_ok`, every failed
  or cancelled start settled with words.
- `src/frontend/tests/unit/workspaceVoiceCredential.spec.js` — the start
  request's credential decision is the only one; the socket carries the ticket.
- `src/frontend/e2e/workspace-voice-auth.spec.js` (`@smoke`, hermetic) — the
  browser's socket URL and first frame. **Not run in this branch** (needs a
  live stack).

## The start route lives under the portal principal

Not an extension of the OSS `voice/start`. Both independent plan reviews landed
on this: a Workspace start that re-spelled `get_portal_principal`'s checks would
already have dropped one (the blocked-client check), and a module-level
`client_portal` import in `routers/voice.py` would drag SQLAlchemy into the
voice router's stubbed unit harness. Under the portal principal every current
and future Workspace gate is inherited. `/stop`, the WebSocket and `/panel`
stay the OSS ones. The agent's voice prompt resolver moved from the router into
`services/voice_prompt_service.py` so `client_portal` never imports a router.

**One uniform 404.** Off-roster, a thread that is not the caller's, and a
portal-token principal are indistinguishable: roster and thread ownership are
evaluated before either answers. A thread id is a 128-bit secret and "not
yours" vs "does not exist" must not be tellable apart (Invariant #8).

## Write-as-you-go, on the live worker

The Agent Detail path saves its transcript at the end of the call. Here that
shape was rejected twice over (both plan reviews):

- **Two uvicorn workers.** `useVoiceSession.stop()` used to send `end` on the
  socket AND `POST /stop`. `/stop` landing on the other worker reconstructs an
  **empty** session from Redis and would have written "Voice call · 0 min"
  before deleting the key; an in-process guard cannot see it.
- **A restart mid-call** loses everything in `session.transcript`.

So each completed turn is inserted the moment the provider reports it, by the
worker holding the live socket (`_record_turn` → `on_turn` →
`persist_voice_turn`): a row with `role`, `source='voice'` and
`voice_call_id=<voice session id>`, scrubbed through `runtime_secret_scrub`
(the ent#279 rule), stamped **strictly increasing** (`get_portal_messages`
orders by `created_at` alone and the two rows of one turn arrive in one tick).
The call closes with one `system` row — `Voice call · N min`, plus `· ended at
the 30-minute limit` / `· ended early: <reason>` — and
`touch_portal_session(added=n, title_if_empty=<first spoken line>)` (the
ent#457 pairing). **A call in which nothing was said writes nothing.** The
Workspace client sends `end` only on the socket (`restStop: false`); the Agent
Detail save-at-end path keeps its shape but is now idempotent (empty-skip,
in-process flag, Redis `SETNX voice_session:{sid}:saved` claim).

**The `saved` frame.** The bridge's `status: ended` frame is sent from
`connect_and_stream`'s `finally`, *before* the WebSocket handler writes. A client
that reloaded the thread on `ended` raced the DB. The handler now sends
`{type: "saved", messages_saved, duration_seconds, reason, message}` after the
rows exist and before `close()`; the composable stops the media on `ended`,
keeps the socket for `saved` (5 s timeout), and flips `active` only then — the
conversation reloads the thread on that falling edge.

## Grouped by call id, never by an opener row

`get_portal_messages` returns the newest 100 rows; a 30-minute call is ~180. A
grouping keyed on a header row falls apart exactly when the call was long
enough to matter, and a typed turn that lands mid-call would split the block.
So the key rides on **every** row (`voice_call_id`), and
`portalVoiceMode.js::groupVoiceBlocks` folds a thread into render items: typed
rows pass through with their original index (Retry needs it); every row with a
call id joins that call's block, placed where the call's first row sits; the
trailing `system` row is the label, and when the window cut it off the label is
derived from what is left ("Voice call · 7 spoken turns"), never an invented
duration. The block renders collapsed (`<details>`), visibly spoken, with no
rating control.

**Readers of the table** (the ent#428 lesson — a column that changes what a row
*is* must be met by every existing reader): `_format_history_context` labels
spoken rows `Client (voice):` / `You (voice):` and budgets them — since #2694 under
ONE total char budget across calls (24k, a whole 30-minute call fits), trimmed
oldest-first with every cut named, the call's label as a bracketed marker; the resend dedup in `_persist_user_turn`
ignores spoken rows (typing the words you just said is a new message, not a
retry); `_title_plan`'s two-message window is bypassed by `title_if_empty` from
the first spoken line; `PortalHistoryMessage` carries `source` /
`voice_call_id`; ratings on spoken rows are accepted via the API but the block
renders no control.

## One timeline, and the agent knows what was said (trinity#2694)

Two defects reported together on 2026-09-10, one per side of the table.

**The read side — the window, not the sort.** The stored order was never
wrong: both writers stamp the same ISO-Z microsecond format and the read
orders by it. `get_history` returned the newest **100 rows**, and a 30-minute
call is ~180, so one call filled the window, every typed turn before it fell
off, and the block — anchored at the call's first row *in the window* —
rendered as the head of the thread. `db.get_portal_thread_window` now counts
the window in **typed turns** (`source IS NULL`; the newest 100 for the
endpoint, 20 for the cold replay): the `(created_at, id)` of the N-th newest
typed row is the threshold, everything at or after it rides along (so a call's
rows come whole), under `PORTAL_HISTORY_ROW_CEILING` (600, the NEWEST survive)
that reports itself as `PortalHistory.truncated`; the chat then shows one
platform line, "Earlier messages in this chat aren't shown", instead of
silently re-creating the symptom at call #9. Both statements order by
`created_at DESC, id DESC` — the `id` tiebreak is a uuid, stable not
chronological, so the threshold and the range agree at a tie. Verified on
SQLite (the test suite) and PostgreSQL (the statements run as-is). The
resend-dedup read (`limit=1`) and the voice prompt's own opening context keep
row semantics — the latter trims oldest-first at 3 000 chars and would have
lost the newest turns under a wider window.

**Past the window — "Show earlier" (trinity-enterprise#594).** The window
read takes a `before` cursor: `GET …/history?before=<created_at>|<id>` (the
previous read's `next_before`) reads the same window shape strictly OLDER than
that row — the cursor joins the base predicate, so the threshold and the range
both page, and it is compared as the stored strings against the same
`created_at DESC, id DESC` order (never parsed), so a page boundary inside a
run of equal stamps loses and repeats nothing. `PortalHistory.has_earlier` is
one `LIMIT 1` probe below the oldest row returned — it covers the ceiling cut
AND a thread of more than 100 typed turns, whose head `truncated` never
reported — and `next_before` is that oldest row's cursor (None on the last
page). A malformed cursor, or one sent with `limit`, is a named 422
`invalid_cursor`; an older page carries no in-flight or last-outcome state;
the cold replay (20 typed turns) is never cursored. `truncated` stays one
release for tabs on the old client. In `PortalConversation.vue` the notice is
now a control above the first row (one fixed-height row: "Show earlier", a
failed page's "Couldn't load earlier messages" with the same control retrying,
"Start of this chat" once paging reached the head). A page is prepended by
`portalThreadPages.js::prependEarlier` (dedupe by id, turns re-paired across
the seam by `executionId`), inside `useStickToBottom.holdPosition`, which
restores the reader's distance from the bottom after the patch and re-applies
it on late growth until their own scroll, a pin or an arrival. A same-thread
reload (a call ended) merges the newest window under the loaded pages
(`mergeWindow`); a thread switch drops them, and a page landing after the
switch is ignored. A call cut by a page boundary folds into one block once the
pages meet (`groupVoiceBlocks` is keyed on the call id across the whole array).
Out of scope: a deep-link anchor to a message older than the window, and rooms.

**The reply poll pays for none of it.** `awaitPersistedReply` polls history
every 700 ms early in a turn; over the window that would be hundreds of KB per
tick, and its count-based detector would break — between the baseline and a
poll the window can shift by a whole call, the count never grows, and a turn
that answered is reported as "check shortly". `GET …/history?limit=N` (1–50,
row semantics, the newest rows) is the poll's narrow read, and
`portalUtils.js::replyFromHistory` finds the reply by **identity**: the
baseline is the newest *typed* assistant row's id (`replyBaseline`), a reply
is new when that id changed, and a spoken reply is never this turn's answer.
Nothing on the route can widen the window.

**The turn side — what the live session never heard.** A call runs on the
voice provider and writes its spoken turns straight into the thread; the
agent's own session was not there. The history replay is dropped on the
resumed path (ent#358 — the session already remembers the typed conversation),
which was true for typed turns and false for spoken ones. A resumed turn is
now prefixed with the **delta**: `db.get_platform_rows_since_last_reply` — the
spoken rows and platform `system` lines later than the newest typed
*assistant* row (the last thing the live session itself wrote; a user-row
cursor would erase a call from every later delta after one failed typed turn)
— rendered by `_format_voice_delta` under `VOICE_DELTA_HEADER`. The cold
replay (`_format_history_context`, rewritten) renders the same rows in the same
form and the delta is *not* added on top, so a cold retry never double-sends.
A held gated turn's notice is not that cursor either — the platform wrote it,
the live session never saw the turn — and neither the delta, the cold replay
nor the voice model's opening summary (`build_portal_context_summary`) ever
reads a turn the skill gate held or refused (trinity#3402, `_not_held`).
One renderer (`_context_lines`) for both: `Client (voice):` / `You (voice):`,
the platform's own row as a bracketed marker `[Voice call · 4 min]` (ent#523
skipped these; a marker keeps "never the agent's words" and stops hiding that a
call ended or Main was reset), whitespace collapsed inside a row so a
transcript line cannot forge a labelled line, and ONE total spoken budget
(`_SPOKEN_CONTEXT_MAX_CHARS`, 24k — a whole 30-minute call fits) trimmed
oldest-first across calls, every cut named by count and nothing pointing the
agent at a place it cannot read. Read before `_persist_user_turn`, fail-soft,
computed in `portal_chat` only (the streaming entry funnels through it).

**No reply lands mid-call once the audio bridge is up — two gates, one lease.**
The tab's composer is inert during a call, but a reply can be in flight from
another tab, a reload, or the headless `/chat` surface, and a reply between two
spoken rows would sit after the cursor and hide the call's first half from the
next delta. So both sides refuse, in words, after their uniform 404:
`start_workspace_voice` answers **409** ("A reply is still being written — wait
for it, then start the call.") when `get_turn_inflight` is set, and both turn
entries (`portal_chat`, `start_portal_turn`) answer **409**
(`category="voice_call_active"`, unbilled, retryable) through
`_refuse_turn_during_voice_call` while the thread's live-call marker
`portal_voice_active:{session}` is set.

That marker is an **owned lease, and the audio bridge holds it** (#2700). The
bridge arms it at connect — the first statement inside the same `try` whose
`finally` releases it, the only placement structurally guaranteed to pair —
stores its own `voice_session_id` as the value, renews it every 15 s on a 60 s
TTL while it lives but never past the call's own cap, and releases it
**unconditionally, last, and only on an owner match**, on every exit. The start
does not arm it any more, and the rule that moved it is worth stating: *a
marker whose only closer lives downstream of a connection that may never exist
is an orphan generator.* `start_workspace_voice` used to write it with the cap
as its TTL, so a start whose audio socket never opened refused every typed turn
in that thread for ~32 minutes — from any tab and from the headless `/chat` —
naming a call the person could not end. Three properties are load-bearing and
none is decorative: the release must be keyed on the bridge's own pre-`try`
local (on `ended.portal_session_id` an `ended is None` return re-strands it, the
same defect moved); the TTL must be a renewed lease (a cap-sized TTL turns every
crash, OOM and routine backend deploy mid-call into this same 32-minute
symptom); and the release must be owner-matched (the key is one per **thread**,
so an unconditional delete lets a closing bridge free the thread of a newer
call — a reload, a second tab). The REST `/stop` still releases, idempotent and
owner-matched, but it is an API-only path: the Workspace passes `restStop:
false` and never calls it. Both reads are fail-open on a Redis outage: a call
over a possibly running turn, or a turn over a possibly live call, beats
silencing either. A client-side lock is never the second gate — it covers one
tab (the review's finding, recorded in `docs/memory/learnings.md`).

Deferred, registered in the debt inbox: cursor pagination for long threads
(the ceiling is the honest stopgap), a transcript file the agent can read
(the budget covers the cap), a partial index on typed rows.

## The session outlives the connection

Gemini Live ends an uncompressed audio session at ~15 minutes and recycles the
connection at ~10, announcing it with `go_away`. The 300 s Agent Detail cap hid
both; a 30-minute cap does not — without this, the receive loop would break on
the provider error and the whole "cap with words" path would never fire (the
strategy review's critical finding). Every session now requests
`context_window_compression` (sliding window) and `session_resumption`;
`_receive_audio_loop` stores each `session_resumption_update.new_handle` and
returns on `go_away`; `connect_and_stream` reconnects with the latest handle
(≤ `MAX_RECONNECTS_PER_SESSION`), the orb shows *connecting* during the swap,
and the watchdog, the browser socket and the transcript are session-scoped.
Types are read through `getattr` so a stubbed or older SDK still connects with
the provider's default lifetime rather than failing at connect time. Benefits
Agent Detail and VoIP too.

**The cap, with words.** `_timeout_watchdog` sleeps to T-30 s, sends the model
a text turn on the realtime channel (`send_realtime_input(text=…)`, not
`send_client_content`, which the SDK says not to interleave with realtime audio)
asking it to say the call is ending and wrap up in a sentence, then at the cap
sets `end_reason="cap"` **before** `end_session` (which cancels the watchdog's
own task). The `status` frame carries `reason` + a client-safe `message`; the
label row records it.

## Modal, with every failure in words

- **Voice control** (`data-testid="portal-voice-call"`) — **moved to the composer
  row by ent#547** (2026-09-07), left of attach, where ChatGPT puts it; it was in
  the header. Same control, same modal call, restyled to the composer's 44px box
  (#2259) because `portalComposerAlignment.spec.js` holds every button in that form
  to it.
  It sits **outside** the wrapper that carries `pointer-events-none` while a call
  is active, and that is the whole reason the move needed care: this is a TOGGLE —
  the same button starts and ends the call — so inside the inert region it would
  render in its pressed styling for the call's duration and refuse the click that
  ends it. A visibly-live control that does nothing is worse than none, and it is
  the dead affordance ent#547's own AC forbids, manufactured by ent#547's own move.
  Escape and the status line's "End call" remain as they were.
  The composer row is now voice-call · attach · dictate · send. The dictation mic
  (browser STT) is a **separate** control and stays: speaking into the field and
  holding a live call with the orb are different capabilities.
- **Voice control (original placement note)**: rendered for platform
  sessions only (`voiceEntryState`); disabled with the reason as its title when
  the instance cannot (`realtime_voice.reason`: voice turned off / no provider
  key). A portal-token client sees nothing — the call is bound to a platform
  user id they do not have, and a disabled control explaining a limitation that
  is not theirs would be a dead affordance with a footnote.
- **The Talk door** (`?voice=1`, #2559): `/workspace?agent=<name>&voice=1` starts
  the call on landing, but the param alone is **never** the authority. The intent
  is armed IN THE APP — `AgentHeader`'s Talk button called
  `portalVoiceMode.js::armVoiceAutoStart()` before `router.push` (that button was
  removed by trinity-enterprise#950, so nothing arms it today) — and
  `voiceAutoStart()` honours it only when armed **and** an agent actually landed
  **and** the principal is a platform session. The armed flag is a module-scoped
  `let`, so it lives exactly as long as the document: a pasted, bookmarked or
  mailed link always arrives on a fresh document and is never honoured. That
  rules out the signed-out attack a browser activation heuristic cannot —
  `bootstrap()` does not run while signed out, so such a link would survive
  unconsumed until exactly the sign-in click that satisfies the heuristic.
  `bootstrap()` owns the strip: **once**, in the `finally`, keyed on the key's
  **presence** (so `?voice=0` is cleaned too), covering the `/workspace/c/:sid`
  early return, the no-`?agent=` fall-through and a throw. Then, after a
  `nextTick`, the shell calls the conversation's exposed `startVoiceCall()`
  through a template ref — the first consumer of that `defineExpose`. A
  `?voice=1` link clicked from *inside* the Workspace is a no-op: nothing watches
  `route.query`, exactly as with `?agent=`.
- **Pre-flight** before any request: insecure origin ("voice needs a secure
  page"), no microphone API, a turn in flight.
- **New chat**: the thread is created (`store.createSession`) and adopted
  BEFORE the call starts, so the transcript has a home before the first word.
  Since #2579 the adoption runs through the conversation's one `adoptSession()`
  seam rather than a hand-written emit — it also raises the `bornHere` flag
  that keeps the provisional "New chat" tab on screen across the round trip,
  and this was one of the three sites that would otherwise have been missed
  (starting a call from a fresh chat would drop the whole strip until the list
  refreshed).
- **While on**: `VoiceOverlay` over the thread region; New chat, the picker,
  star, Reset, the tabs (`PortalChatTabs :disabled`), attach, mic, textarea and
  Send inert; the speaker toggle hidden; one status line
  (`portal-voice-line`) reads the orb state or the tool at work, plus "End the
  call to switch chats · Esc ends". **Escape** ends the call before the
  turn-cancel rule runs. The shell refuses `openThread`, `newChatWithAgent` and
  ⌘J while `voiceCall.active`; a route-driven change (browser back) ends the
  call gracefully inside the conversation instead; unmount ends it too — the
  bridge keeps the transcript in every case.
- **Ended other than by End**: the status line shows the server's words or the
  reason's sentence (`endedNotice`) with Dismiss; a failed start lands in the
  existing `voiceError` line above the composer with the server's `detail`
  (`startFailureReason`). The chat is unblocked the instant `active` falls.

## The canvas column

`PortalVoiceCanvas.vue` replaces the rail (and Agent details) for the call's
duration — two flex **shares** of a zero basis, `sm:flex-[3_1_0%]` against
`<main>`'s `sm:flex-[2_1_0%]`, never `w-[60%]` / `w-[40%]`: those summed to
100% + the 18rem sidebar and the shell's `overflow-hidden` clipped the canvas
column off the right edge (#2581, measured at 296px on a 1280px viewport by
#2583). Below `sm` the orb has the
stage and the canvas stays behind the strip's Canvas tab (mobile is
trinity#710). It reads `GET /api/agents/{name}/voice/{sid}/panel` — the agent's
`main` canvas whatever its audience — through `CanvasPanel` (one rendering
layer), refetching when the bridge reports a panel verb finished
(`panelVersion` bumps on `tool_result` frames whose tool is one of the six, and
on a `task` frame whose state is `finished`/`failed` — a background task may
have drawn, ent#551) plus a 3 s safety poll for boards rewritten some other way. The 300 ms poll of the
retired page was ~6,000 reads per 30-minute call for a surface the socket
already narrates. After the call the rail's Canvas tab shows the same board:
a **platform principal reads every audience in the Workspace**
(`agent_page.canvas_audience_for`), which is why the session writes at
`operator` like Agent Detail — `roster` would only add exposure. See
[agent-canvas.md](agent-canvas.md) → Audience.

### The swap is one motion, and the orb stays round (#2640)

Starting a call used to snap: `<main>` toggled its share, the rail was swapped
for the canvas in the same frame, and End call jumped back. The orb was then
drawn as an ellipse.

**The layout.** `flex-grow` is a `<number>` and therefore animatable, so the
share transitions rather than toggling — 300 ms ease-out on `<main>`, and the
canvas column ramps its own grow `0 → 3` over the same curve through Vue
enter/leave classes (a newly inserted element has no value to transition
*from*, so the ramp cannot be a class toggle). Opacity rides the same
transition, so the canvas's content is not re-wrapping in view while the column
is still moving — the layout-stability rule in `design-system-contract.md`.
Instant under `prefers-reduced-motion` — and that needs **two** classes on every
transitioning element, not one. `motion-reduce:transition-none` emits only
`transition-property: none`; the `duration-300` beside it still applies, so
`transitionDuration` stays `.3s`, and that is the exact property Vue's
`getTransitionInfo` reads to decide how long to keep a leaving element alive.
With `transition-none` alone nothing animates but `@after-leave` still resolves
on a 300 ms fallback timer — a reduced-motion user saw the canvas vanish, an
empty right column, then the rail appear. `motion-reduce:duration-0` drives that
timeout to 0. Caught in review on #2640; the class-counting test passed because
it asserted the class string rather than the behaviour, so it now counts both.

Two consequences worth writing down:

* **The `v-if` / `v-else-if` chain is gone.** A `<Transition>` wrapper breaks
  the adjacency a chain needs, so the exclusivity the chain used to guarantee by
  construction is now a named computed both arms read
  (`voiceCanvasHasColumn`). Deriving one from the other is what keeps them from
  drifting into both claiming the column.
* **The rail waits for the canvas to finish leaving** (`voiceCanvasLeaving`,
  set by the transition's own `before-leave` / `after-leave`). Vue keeps a
  leaving element in the DOM for the duration of its transition; without the
  gate the rail would mount at its full fixed width beside a canvas that is
  still shrinking — three columns in a row sized for two, `<main>` squeezed by
  flex for 300 ms, a worse jump than the one being fixed.

**The rail column is a width, not a step (#2676).** Two of the three columns
interpolated at first and the rail did not: it was a bare `v-if` on a `shrink-0`
flex sibling whose `<aside>` carries no width transition, so on call end it
appeared at full size in one frame — 48 px collapsed, 384 px open, or whatever
`--ws-rail` had been dragged to, which on a wide rail is a **larger** step than
the 211 px snap this work set out to remove.

The width now lives on a **wrapper this view owns**, not on `PortalRail`'s own
`<aside>` — the same shape the sidebar column three columns to the left already
has (`shrink-0 overflow-hidden` plus an explicit `--ws-` width). `--ws-rail` is
the *rendered* width (48 px collapsed, the dragged width open), so one binding
covers both states and agrees with the inner aside at rest.

It ramps through Vue enter/leave classes rather than an always-on
`transition-[width]`, and that is the load-bearing part: the same variable is
rewritten on every `pointermove` of a rail drag, so a permanently-transitioned
width would make dragging the rail rubber-band by 300 ms. Vue adds the active
class only for the enter/leave window and removes it afterwards, so a drag stays
instant. `!w-0` is `!`-marked for the reason the canvas's `!grow-0` is — both are
single-class selectors setting the same property, so without it Tailwind's output
order would decide the winner.

Measured in a headless Chromium against the real built stylesheet rather than
argued from the classes: mid-transition the column is at 322 px of its 384 px
(so it interpolates rather than stepping), it settles at 384 px, under
`prefers-reduced-motion` it is at 384 px immediately, and a drag issued after the
active classes are removed lands at its new width in the same frame.

**This retires `voiceCanvasLeaving`.** That flag held the rail out of the row for
the length of the canvas's leave transition, because a rail mounting at its full
width beside a still-shrinking canvas put three columns in a row sized for two. A
rail entering from zero width is complementary to a canvas leaving towards zero
grow — the row's total is conserved at every frame — so the hazard is gone by
construction rather than held off by a flag, and the two motions now overlap
instead of running back to back. The reduced-motion reasoning the flag's comment
carried is not lost: it belongs to the transition classes themselves and is
pinned by the class-counting test, which requires both `motion-reduce` classes on
every transitioning element, including the two added here.

**One accepted discontinuity.** `thirdColumnResizable` is gated on
`!voiceCall.active`, so the 8 px resize handle still appears and disappears in
one frame at the ends of a call. It is 8 px against a column that moves 384, and
giving the seam its own transition would mean a second animated element whose
only content is a 1 px line.

**The orb.** `VoiceOverlay.vue::resizeCanvas` sized the canvas bitmap **once**,
from the `watch(canvasEl)` that fires on mount — no `ResizeObserver`, no window
listener, no per-frame check — while the canvas is `absolute inset-0 w-full
h-full`. Any later change to the column's width therefore left CSS stretching a
stale bitmap, which is the squashed orb; the overlay also mounts in the same
tick the call re-lays out the columns, so the single measurement could capture
the pre-call width on its own. It now observes:

* a `ResizeObserver` catches the box moving under a stable window (the column
  swap, a rail drag, a flex reflow), which a window listener never sees;
* a `resize` listener catches a `devicePixelRatio` change — dragging the window
  to a different-density monitor resizes no box at all, so it fires no observer.

The bitmap is sized at `css × devicePixelRatio` (capped at 2 — a 3x display
would quadruple the fill cost of a full-column particle field for detail nobody
can see at this blur radius) and the render loop draws in **CSS pixels** via
`ctx.setTransform`, so the 45px core and the particles' fixed radii keep meaning
what they meant before DPR scaling existed. Resizing **re-scales, never
re-seeds**: the particle field lives in a fixed coordinate space around (0,0)
and is seeded once in `startLoop`, so the orb does not restart when the column
moves. A zero-sized box (hidden, or not yet laid out) is ignored rather than
throwing the last good size away, and a same-size measurement does not touch
the bitmap — assigning to `canvas.width` clears the canvas, so an observer
firing on a sub-pixel reflow would otherwise blank the orb continuously.

## Files

| File | Role |
|------|------|
| `src/backend/client_portal/voice.py` | `realtime_voice_capability`, `start_workspace_voice`, `build_portal_context_summary`, `persist_voice_turn`, `persist_voice_call_end`, `call_label` |
| `src/backend/client_portal/router.py` | `POST /agents/{name}/voice/start` under `get_portal_principal`; canvas routes pass `canvas_audience_for(principal.is_platform)` |
| `src/backend/client_portal/{models,db,service,agent_page}.py` | `PortalRealtimeVoice`, `PortalVoiceStart{Request,Response}`, `PortalHistoryMessage.source/voice_call_id`; `add_portal_message(source, voice_call_id)`, `get_portal_messages` selects both; `_format_history_context` labels + budgets, dedup ignores spoken rows, roster field; `canvas_audience_for` |
| `src/backend/services/voice_prompt_service.py` | the voice prompt resolver, lifted out of the router |
| `src/backend/services/gemini_voice.py` | `VoiceSession.portal_session_id/client_email/end_reason/end_message`, Redis metadata + reconstruction of every field, `_build_live_config` (compression + resumption), `go_away` reconnect loop, `_record_turn` → `on_turn`, the T-30 s cap notice, `claim_transcript_save` |
| `src/backend/routers/voice.py` | JWT before session lookup; `on_turn` → portal persistence (function-local import); arms the live-call lease at connect, renews it, releases it unconditionally in the `finally` (#2700); `finally` → `persist_voice_call_end` or the claimed `_save_transcript`, wrapped so a raising close-out still reaches the gemini cancel / `saved` / close; `saved` frame; `status` frames carry `reason`/`message`; `/stop` never writes for a portal-bound session |
| `src/backend/db/{schema,tables,migrations}.py`, `migrations/versions/0057_portal_messages_voice_source.py` | `enterprise_portal_messages.source`, `.voice_call_id` (nullable), both tracks |
| `src/backend/config.py`, `docker-compose*.yml`, `.env.example` | `WORKSPACE_VOICE_MAX_DURATION` (1800) |
| `src/frontend/src/components/portal/portalVoiceMode.js` | the pure rules: `voiceEntryState`, `voicePreflight`, `voiceHeaderLine`, `endedNotice`, `startFailureReason`, `groupVoiceBlocks`, `voiceCallLabel*`, `VOICE_SPLIT`, `isPanelTool`, `canvasChanged` |
| `src/frontend/src/components/portal/PortalConversation.vue` | the Voice control, the modal state, the orb mount, the status line, the collapsed transcript block, Escape, the graceful stops; the ent#440 loop removed |
| `src/frontend/src/components/portal/PortalVoiceCanvas.vue` | the right column |
| `src/frontend/src/components/portal/PortalChatTabs.vue` | `disabled` prop |
| `src/frontend/src/views/Portal.vue` | `voiceCall` state, the 40/60 swap, navigation refused while on |
| `src/frontend/src/composables/useVoiceSession.js` | `startWith(requestFn, {restStop})`, `endReason`/`endMessage`, `panelVersion`, `awaitSaved`, the `saved` handshake, pre-flight |
| `src/frontend/src/stores/clientPortal.js` | `realtimeVoice` from the roster; `startWorkspaceVoice` |
| `tests/unit/test_ent534_workspace_voice.py` | the backend properties above (28 tests) |
| `src/frontend/tests/unit/portalVoiceMode.spec.js` | the pure rules + the source guards (42 tests) |

## Long tasks, and how the agent speaks around them (ent#551, ent#576)

A call can **start a long task, say so, keep talking, and come back with the
result when it lands.** `run_task` on a Workspace call answers the model at
once with a task id (`t1`, `t2`, …); the turn runs as the agent in this thread
(ent#535) in the background, and both its rows land here stamped with the
call's id — typed rows with an *asked during a voice call* caption, outside the
spoken block, so the #2694 delta logic never sees them as speech. Two #2694
seams had to learn what a call's own turn is: the live-call guard
(`_refuse_turn_during_voice_call`) lets a turn carrying `voice_call_id` through
— it had refused every `run_task` since #2694 landed after ent#535, so the call
could not run a single task — and the delta cursor
(`get_platform_rows_since_last_reply`) skips a reply that carries one, so a task
landing mid-call cannot hide the call's first half from the next typed turn. When the task
finishes (or fails, with its reason) the platform injects a notice into the
live call at a **natural boundary** — the model not mid-turn, both sides quiet
for 2.5 s, no other tool call pending; held at most 20 s — and the agent brings
it up, naming which request it answers. The agent says what it started **once**
(the acceptance asks for a line only if none was given), and a notice the model
happens to read aloud is scrubbed from the transcript. At most **3** tasks run
at once; at the cap the agent says so rather than queueing silently. If the
model does not say what it started within 4 s of dispatch (a filler just before
the call counts), the platform nudges it — the acknowledgement is structural,
not a hope. Ending the call cancels nothing: a task still running completes and
lands in the chat. The orb shows work in flight as a persistent badge naming
the task (the `task` frame), distinct from the amber per-call badge; the canvas
column refetches when a task lands; and the thread stays read while the call is
on, so the sidebar never badges the conversation the person is in.

The model is told **once** how to speak around tools, for the whole cycle
(`spoken_etiquette_instruction`, built from the session's manifest): announce a
wait, not an action (no filler for a canvas write — the drawing appearing is the
acknowledgement); say it once (after a result, add what is new; never restate
the announced intention; never read the canvas aloud — point and interpret);
one narration per sequence; report a failure once, with its reason. The
mechanics live in [voice-chat.md § VOICE-007](voice-chat.md); the requirement is
`runtimes.md` §29.7 / §29.11.

### Two first-run defects (ent#551 QA)

- **A call started from a new chat died at 5 s.** `startVoiceCall` creates the
  thread and adopts it before the call starts; the shell's route replace then
  changes the `sessionId` prop from null to that id a moment later, and the
  thread-change watcher — right for browser back and deep links — ended the call
  it had just started; the 5 s was the `saved`-frame timeout inside that stop.
  `portalVoiceMode.js::threadChangeEndsCall` is the rule now: an agent change or
  a switch to a *different* thread ends the call; the call's own thread arriving
  does not.
- **The mic worklet was a `blob:` script the CSP blocks.** Every call logged
  "Loading the script 'blob:…' violates the following Content Security Policy
  directive" and fell back to the deprecated ScriptProcessor. The processor is a
  static file now (`public/mic-capture.worklet.js`, `utils/audio.js::MIC_WORKLET_URL`),
  loaded from `self`; neither CSP needs `blob:` in `script-src`.

## Known limits

- The completion notice is a text turn on the realtime channel (the ent#534
  cap-warning path), so "natural boundary" is decided platform-side from the
  provider's `model_turn` / `turn_complete` / `interrupted` signals and the
  input-transcription clock — not by the provider's own scheduling. Native
  non-blocking function calling (`Behavior.NON_BLOCKING` + `WHEN_IDLE`) would
  hand that decision to the model; it is not wired because its support on the
  current Live model is unverified.
- Mobile keeps the orb full-stage with the canvas behind the strip (trinity#710).
- Rooms are out of scope — turn-taking with several agents is a different problem.
- The 30-minute default is trusted only after a live call past 15 minutes on a
  real key (the reconnect path is unit-tested, not soak-tested here).
- The JWT rides the WebSocket query string (pre-existing; debt registered).
- **The `/start` → connect gap is unmarked.** Between the start returning and
  the bridge arming its lease, a typed turn from a second tab or the headless
  `/chat` can land. It posts and is answered normally — no new state, string or
  default, and nothing is lost: spoken rows are written as they happen and the
  post-call delta still carries everything to the agent's next typed turn. What
  is lost is that the *voice model's opening context*, built at start time, does
  not contain that one message — i.e. this is precisely where "a reply between
  two spoken rows sits after the cursor and hides the call's first half" becomes
  possible again, which is why the claim above is scoped to "once the audio
  bridge is up". The gap is not new in kind: the start already leaves one open
  from its `get_turn_inflight` check to the mark, spanning the prompt resolve,
  the thread read and the provider round trip; #2700 roughly doubles it. Closing
  it would need a grace mark at `/start` — a setter whose only release is a TTL,
  i.e. a smaller copy of the dead end that was removed.
- **A bridge whose peer died half-open holds the lease until the socket is torn
  down**, bounded by the renewer's own `cap + 120 s` lifetime plus one 60 s
  lease — today's bound plus one lease in the worst case, and ~0 s in every
  normal one. That bound is why the renewer cannot outlive its own call. The cap
  path is the one to watch: `useVoiceSession.js::_onEnded` neither sends
  `{"type":"end"}` nor closes, so the socket closes only on the client's 5 s
  `saved`-frame timeout.
- **The marker is one key per thread**, so two deliberate concurrent calls on
  one thread share it, and the owner match narrows that rather than closing it.
  Two live bridges renew alternately, so the value flip-flops between their two
  ids: a closing call frees the newer one only if its own id happened to be the
  last write, and the newer call's next tick re-arms within 15 s. The permanent
  free an unconditional delete would have caused is gone; a ≤15 s window in a
  deliberately rare shape is not.
- **A release is not durable while the lease's renewer is still alive**, which
  is the same fact seen from two sides. The bridge cancels its renewer as the
  first statement of its `finally`, but `asyncio.to_thread` hands the Redis
  write to a worker thread cancellation does not reach, so a renewal already
  inside that write can land after the release — the thread keeps refusing
  typed turns for ≤60 s (one lease) after the call ends, self-healing, with the
  read still fail-OPEN. The REST `/stop` sees the same thing at a coarser
  scale: it releases, and a bridge that is still up re-arms within a tick, so
  that path frees the thread only once the socket is gone.
