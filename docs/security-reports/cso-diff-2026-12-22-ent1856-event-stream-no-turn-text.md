# /cso --diff — fix/1856-event-stream-no-turn-text (abilityai/trinity-enterprise#1856)

Date 2026-12-22 · cso 1.2.3 · daily gate · diff against `dev` at `3411f1378` · not a full run.

Scope: what the two live event streams (`/ws`, `/ws/events`) deliver. An `agent_activity` event reached every connection that may see the agent and carried the first characters of the prompt, of a task's answer, and the run's error text. The diff makes the event a trigger (identifiers only), cut by one allowlist on the way into the stream and on both ways out, and has the Dashboard timeline read the text over HTTP.

## Findings

One open, and it is not from this diff. The others were found by two independent reads of the diff and are fixed on the branch.

| # | Sev | Conf | Category | Finding | State |
|---|---|---|---|---|---|
| 1 | MEDIUM | 8/10 | identifier-that-is-a-key-on-another-door | The event kept the execution id of every run, also of a run a public link started. An open link has no visitor identity, so its own routes answer for the link plus that id with no sign-in (`src/backend/routers/public.py`, `_visitor_execution`) | fixed on branch |
| 2 | LOW | 9/10 | doc-claims-a-control-that-is-not-there | The new text said the HTTP routes already narrow every caller the stream reaches. An agent's key outside a turn reads every row of an agent it may reach (`security.md` §5d, the key row) | fixed on branch (wording) |
| 3 | LOW | 8/10 | event-names-an-agent-outside-the-roster | `/ws/events` decides delivery on the event's one agent name. An event about agent A that names agent B in `details.source_agent` / `target_agent` reaches a connection that sees A and not B (`src/backend/services/event_bus.py`, `_event_is_visible`) | open, predates the diff, recorded in `security.md` §5d |

Exploit path for 1, before the fix: a person an agent is shared with opens `/ws`, or `/ws/events` with their own key. A visitor chats on the agent's open public link. The listener receives the event with `details.execution_id` and `triggered_by: "public"`. Holding the link's address, which is handed out by design, the listener asks the link's status route for that id with no sign-in and reads the visitor's answer, or follows its live transcript, or stops the turn. The signed-in routes refuse the same row to that person. This predates the diff (the event carried the id and the text before); the diff would have left the id as the remaining way. Fix: an event of a run a public link started carries no execution id, on the way in and on both ways out; `ActivityService` puts the row's trigger on the start and on the end event so the rule sees it on both; `watchdog_recovery` names the agent and the action, not the run. A link whose agent requires an email was not affected: its routes take the visitor's session first.

After this run, the review of the pull request found one more sender of finding 1's id: the event that records a stop (`execution_cancelled`) carries the stopped run's id under the stopper's trigger (`user`), so the trigger rule kept it for a public link's run, stopped by the visitor or by the owner. Fixed on the branch: an execution id now goes only on the activity types whose event names the run's own trigger (`chat_start`, `agent_collaboration`, `self_task`); every other type sends none, and a census of every `track_activity` call fails on a new producer. Proved through the stop's own producer for seven listeners; 11 hand changes, all red. An event that names no trigger sends no id either; 6 hand changes, all red. Finding 2 describes the base this run used: dev has since narrowed an agent's key over HTTP by whose key it is (`security.md` §5d).

Finding 3 discloses an agent's name to a connection that already sees an agent it works with, and no text. It is the documented behaviour of that door (`/ws` requires every named agent). Changing it changes which events an outside listener receives, so it is not folded into this diff.

## Checked and clean

- **No way around the cut.** The only senders to a stream client are `StreamDispatcher._fanout` and `_catchup`, both after `thin_event`. The only writer to the outbound queue is `EventBus.publish`, after the cut. Resync frames are fixed dicts. The debug route returns counters only, behind `require_admin`. Nothing else reads the stream; the scheduler publishes nothing. `_payload_for` (the Workspace cut) runs after it.
- **Kind matching.** All 56 `broadcast` / `broadcast_filtered` / `publish` sites read, the optional module's included: no list, nested or double-encoded activity payload, no `type` / `event` mismatch. Outside the kinds the diff cuts, none carries turn text or a person's email. Hardening found on the way: an entry whose payload is not a JSON object (never written by `publish`) now delivers nothing of itself, and a `scope=control` entry is never cut, also when its kind is a name the cut knows.
- **What the kept fields can hold.** `source_agent` must equal the calling agent key's own identity; `triggered_by` is a literal, a channel type or set behind the internal secret; `activity_type` is an enum; a producer's extra details never override a kept key; the action of a collaboration or watchdog event is kept only when it is one lower-case word.
- **Routes keyed by the id, for a person.** Detail, log, live stream, stop, running list, report-back, timeline, the A2A task routes and the Workspace routes each ask who the caller is. The one that did not is finding 1.
- **Failure direction.** `thin_event` cannot raise on any JSON value. If the fan-out raised, the entry is skipped and the reader restarts: closed, with a short stall. A raise in replay ends the replay: closed.
- **Replay.** Every replayed entry is cut, then filtered, then projected, so an entry stored before the upgrade or written by a worker still on the old code reaches no client with its text. Stored entries are not rewritten; they age out of the trimmed stream.
- **Frontend.** No `v-html`. The timeline re-read is one per burst, at most four a minute, only while the timeline is on screen and the tab is visible, and it is cancelled on leaving. No reader depended on a removed field.
- **P2 Secrets**: the added lines scanned for key prefixes, private keys, addresses and non-placeholder emails: none. **P3 Supply chain**: no dependency or lockfile change. **P4 CI**: no workflow change. **P5**: no image, compose or migration change.
- **P7**: no new text from outside enters an agent's prompt; less text leaves the platform (ASI07, broadcasts carry identifiers only). **P8**: hidden-character scan of the added lines: 0.
- **P9 A01**: the two socket doors deliver less; no route added or changed. **A10**: stated above; the cut is an allowlist, so a field a producer adds later is not sent until it is named.
- **P10 STRIDE (delta)**: Information disclosure: closed for turn text on both doors, live and replayed, and for the public link's id. Denial of service: the re-read is bounded. Nothing new for the other four. **P11**: no new stored data; the text was already on the activity and execution rows.

## Verification

- Changed code proved by breaking it: 29 hand changes in the backend and 15 in the frontend, each turning at least one test red; every file restored from a copy and compared byte for byte. The frontend spec is also red on the base store (12 of 17).
- The tests drive the real `ActivityService`, `EventBus.publish`, fan-out and replay over an in-memory stream, with client slots built by the two doors' own identity resolvers on a seeded database: 106 backend tests, 19 frontend tests.
- Pinned guards at the branch head, 369 files in one process: 16,252 passed, 89 failed, 78 setup errors. The 89 failing ids are the same on an untouched copy of the base, none is on the branch only; the 78 setup errors are tests that start the whole app in a subprocess, which stops at an import this host's environment lacks (`opentelemetry.exporter`).
- After this run, one frontend change was added: the live handler draws a timeline bar only for what the timeline read keeps. A display filter over fields the event already carries, no new data and no new request; 11 more hand changes, all red, and 16 more store tests.
- Verifier: two independent fresh-context reads (one structural, one security) that were given the diff and the invariants, not the producer's conclusions. Finding 1 was confirmed in the code of the public routes before the fix.

## Coverage gaps

- No stack was started: two real sockets, a real visitor on an open link and the Dashboard in a browser are left to the check on a running instance.
- No image was built, and no dependency scanner ran, because no dependency changed.
- The audit host's own failures (packages missing from its environment, pin-parity tests, one macOS `sed` difference) are the same on a copy of the base; the pull request's CI regression diff is the authority for them.

Totals: 0 critical, 0 high, 1 medium, 2 low; open 1 (low, predates the diff). Diff run: no trend.
