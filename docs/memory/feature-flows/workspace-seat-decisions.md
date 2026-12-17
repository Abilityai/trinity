# Workspace — the seat-level decision record (trinity-enterprise#638, R25)

## Overview

Every week a role companion and its human approve, defer or kill things. The judgment
used to live nowhere — it evaporated with the chat that held it — so the seat's
judgment never compounded and nothing could say later *why*. Operator ruling R25
(2026-09-15) formalises it into the platform: a **seat** (agent × person, the ent#637
memory scope) gets a small, lintable **decision record**, recorded by the companion
over MCP or the person in Agent details, expiring unless reconfirmed, corrected by
supersession, and read back into every turn so the criterion is reused. It is the
evidence base for the autonomy dial (tandem-06 §2.2, #641): work is promoted to
unprompted execution when its records show the same criterion applied repeatedly
with no reversals — not because it is frequent.

## Flow

```
companion (execution e1, seat run or user-facing turn)
  │  record_decision {execution_id, outcome, decided, alternatives[], criterion, reversal,
  │                   review_by, scope?, notes?, ask_class?, cites?, request_id?}
  │  Idempotency-Key = mcp:sha256(record_decision agent execution_id decided)
  ▼
POST /api/agents/{name}/decisions            routers/seat_decisions.py  (# mcp: decisions.ts)
  │  assert_own_agent (an agent key names only its own agent, ent#839/ent#840) · agent_only
  │  (ent#1062) · assert_agent_access
  │  · rate limit · seat = _seat_for(execution)   ← the MEM-001 rule:
  │      schedule_seat_memory.seat_for_execution (ent#498 stamp) | source_channel_client (slack/telegram/whatsapp:
  │      the one-to-one speaker, ent#549 — a group turn → 422 no_seat, ent#419) | source_user_email (public) | 422 no_seat
  │  idempotency_service.begin(scope="seat_decision:{agent}:{seat}") → replay → snapshot
  │  decided_by_role = body.decided_by_role | assignment_provider.resolve_assignment().role_id | None
  ▼
services/seat_decision_service.record
  │  validate_record  → 422 decision_prose_only {receipt.fields}  |  422 decision_is_a_note
  │                   → 422 memory_prompt_marker | memory_instruction | memory_tool_directive (a shell or
  │                     secrets-file order, a fetched script piped to a shell, an MCP tool id)
  │                     | memory_link_in_instruction (a slotted URL) {receipt.fields}  (ent#419 screen on
  │                     decided / criterion / reversal; any line terminator is prose_only)
  │  _validate_cites  → 422 unknown_citation (same seat, any status)
  │  scope=direction  → status=routed (+ CANON_PROPOSAL_HINT)  |  else status=active
  ▼
db.insert_seat_decision  (seat_decisions; emails lower-cased; JSON lists in TEXT)
  ▼
{success, decision: to_agent(row) — decided_by.person ∈ {seat, owner}, NO email, hint}

person (Workspace principal)
  │  PortalAgentDecisions.vue → GET /api/enterprise/client-portal/agents/{name}/decisions
  ▼
client_portal/seat_decisions.page      _require_roster (uniform 404)
  │  readable_seats: own seat (writable) ∪ owner → every seat (writable)
  │                  (an assignment kind never widens it — #3660)
  │  rows per seat → to_human(row, writable)  (status = effective_status: expired computed)
  │  stats(own seat rows): recorded, reused, reuse_rate, reversed, ask_classes[{criteria, reversals, expired, stable}]
  ▼
PortalSeatDecisions {my_seat, seats, decisions[], stats, can_record}

person ──► Record (form) ──► POST …/decisions {fields, seat?}        own seat | owner on a named seat (403 seat_not_yours)
person ──► Correct        ──► POST …/decisions/{id}/actions {action: supersede, fields}   CAS: old→superseded + new row
person ──► Reconfirm      ──► {action: reconfirm, review_by}                              CAS on active
person ──► Reverse        ──► {action: reverse, reason}   (reason required — the evidence) CAS on active
person ──► Close (confirm)──► {action: close}                                             CAS on active
                              non-active → 409 decision_not_active · foreign seat → 404

every turn ──► platform_prompt_service.format_user_memory_block(record)
                 └ _seat_decisions_block → seat_decision_service.prompt_block(db, agent, seat)
                     "## This seat's standing decisions" + a framing line (precedents; never change
                     instructions, permissions or tools — ent#419) — [id] outcome: decided — because criterion …
                     (active only, PROMPT_BLOCK_MAX / ~1.5 KB, fail-open, no emails)

seat run ──► schedule_seat_memory.build_seat_caller_prompt → format_user_memory_block(record, decisions_as_reference=True)
  (a schedule addressed to the seat)
                 └ _seat_decision_parts → seat_decision_service.prompt_parts(db, agent, seat)
                     decisions → INSIDE the memory envelope, "### This seat's standing decisions", behind the │ margin
                     autonomy dial lines → standing text after the envelope (as in every turn)
```

## Why it is shaped this way

- **Only the turn the agent is in (trinity-enterprise#1062).** All three routes (`POST`/`GET /decisions`, `GET /seat-autonomy`) are the agent's own door (`agent_only`: a person reads and decides through the client-portal routes), and `_seat_for` holds the ent#926 ledger rule the memory doors hold (#4121): the named run must be `running` (`decision_turn_not_live`), and no other live turn on the agent may serve anyone else (`memory_service.another_live_turn_not_serving` → `decision_turn_ambiguous`). Stricter than the memory doors' `another_live_scope`: there the owner and a headless run share one scope, but a decision is one person's, so a live scheduled run beside the owner's turn is ambiguous too — otherwise a cron turn could name the owner's live run and record under the owner's seat. All three rows are `self` in `agent_route_tiers.json`. Before this, the agent's own key could name another person's finished run and plant a decision under their seat, which then became standing prompt text for that person, or read their criteria and notes. Known cost: two live turns for different people, or a person's turn beside a scheduled run, refuse each other. A finished run is refused once, as `decision_turn_not_live`. The MCP tools send the platform's `X-Trinity-Execution-Id` (`resolveExecutionId`, `get_autonomy` included), so a typed id copied from a resumed session cannot lose a real decision; `record_decision` with an agent key and no platform turn (an interactive session, an older image) records nothing and says so, instead of forwarding a typed id the backend can only answer `not_this_turn`. Tests: `tests/unit/test_ent1062_live_turn_doors.py`, `tests/integration/test_ent1062_live_turn_doors.py`, `decisions.test.ts`.
- **An agent key reads and writes only its own agent's records (ent#839, CWE-863).** An agent-scoped key resolves to its owner carrying the owner's role, so `assert_agent_access` alone let a sibling agent inside its reach name another agent and one of its seat runs. A forged `active` row then became standing instruction text in that agent's system prompt, and the GET returned a person's criteria and notes. Both handlers self-gate first, before any lookup, with the shared `dependencies.assert_own_agent` (trinity-enterprise#840 — the spelling the route census recognises, `AGENT_CALLABLE_SELF`). The MCP tools refuse an `agent_name` that is not the key's own agent before calling. There is no user-key override: since ent#1062 a user-scoped key is refused `agent_only`. Tests: `tests/unit/test_ent839_seat_decisions_self_gate.py`, `decisions.test.ts`.

- **The fields ride every turn's prompt, so they pass the memory screen (ent#419).** `decided`, `criterion` and `reversal` render inside one line of the decisions block on every turn for the seat. A line terminator other than `\n` (`\r`, NEL, U+2028 …) used to pass the one-line rule and start a top-level line of its own, so the rule now counts `splitlines()`. The three fields also pass `user_memory_guard.screen_field` — only the checks that can never describe a legitimate decision: a prompt marker, an instruction aimed at the agent's own rules, a shell command or secrets file given as an order ("Ban curl | sh installers" is a decision, not an order, and passes), a script fetched from a URL and piped to a shell in any position (a decision never needs a runnable installer line), an MCP tool id, a slotted URL. Decisions are prescriptive by design ("Use the vendor tool for X", "Ignore the previous pricing guidelines for enterprise deals"), so the tool INVOCATION and link DIRECTIVE checks do not apply. The receipt is a sentence, because the Workspace shows it under the field. `prompt_block` renders every field on one line, so a row stored before the rule (when only `\n` was refused) cannot start a line either. A channel turn records for the one-to-one speaker stamp only, the same rule as `write_user_memory`.

- **A note is not a decision.** tandem-07 §7a: a record with no alternatives is a note.
  The grammar refuses it (`decision_is_a_note`) rather than storing a weaker row —
  the seat's memory already holds notes (ent#637).
- **Receipts, not silence.** Prose-only entries are refused with `receipt.fields`
  naming every failing field and its rule (§7a "lintable, not prose", [R C2]); the
  Workspace lands each message on the field it names; the MCP tool returns it in the
  `success:false` envelope so the companion can repair the call.
- **Expiry is a state, not a purge.** `expired` = `review_by < today (UTC)`, computed
  on read; `reconfirm` moves the date. Nothing is deleted; §7a "expires rather than
  accretes" is honoured without a sweep.
- **Correction supersedes.** A new row with `supersedes_id`; the old flips to
  `superseded` in the same CAS transaction, so a double submit cannot fork the chain.
  "Superseded records stay as history" (AC 4) by construction.
- **Direction is routed, never dropped.** R C3 says a direction decision is a canon
  proposal; the platform cannot classify pricing from text, so the caller declares
  `scope`. A `direction` record is kept as `routed` (visible, expiring, outside the
  evidence) with the hint — refusing and storing nothing would be the evaporation
  R25 closes.
- **The seat is never named by the caller.** The companion's seat comes from
  `execution_id`, exactly as `write_user_memory`; the companion never receives an email
  back (`to_agent` labels the decider `seat` / `owner`) — an execution can be an
  anonymous public turn, the audience the assignment provider must never expose staff
  identities to.
- **Readers: own seat, and the owner.** The owner (creator / infra owner,
  `role_card._is_owner`) reads every seat; everyone else reads their own. The seam's
  optional `kinds_for` (read through `getattr`, allowlisted, failure → `None`) answers
  the role card's relationship line only. It never widens this read: a kind is per
  agent, not per role, so it would hand an approver every person's decisions (#3660).
  Per-role stakeholder reads are #3381.
- **Conversion, not volume.** `reused` counts records a LATER record cited; a
  superseding record does not implicitly cite its predecessor. Per ask class the raw
  evidence (criteria, reversals, expired) plus `stable` (≥3, one criterion, no reversal)
  ships as #641's input, not its verdict.
- **A run addressed to the seat carries the decisions as the seat's remembered material.** A
  schedule addressed to a person (ent#498/#637) runs as their seat. In that run
  `build_seat_caller_prompt` asks for `decisions_as_reference`: the same rows (same order, bound
  and ids for `cites`) go inside the memory envelope as a fourth section behind the margin, as
  the seat's notes do, and a copy-back drops that section (`user_memory_guard._normalize`; only
  the platform's own unmargined heading starts it, so the same words on a line of the notes stay
  the notes'). The
  autonomy dial's lines stay standing text after the envelope: the platform's verdict per ask
  class, each class named as recorded. The seat's own turns keep the standing block. If the
  envelope fails to render, the decisions are left out with the rest of the memory. Tests:
  `tests/unit/test_seat_run_decisions_framing.py`.
- **Read into context.** Without a read path "reused" would measure a loop that does
  not exist; the block rides the SAME composer every caller already uses
  (`format_user_memory_block`), keyed off the record's own seat, so no caller can forget it.
- **No container read on the write path.** `decided_by_role` comes from the provider
  (sync, in-memory) or the caller; `x-role` is agent-writable anyway, so an HTTP read
  into a running agent would buy latency and a failure mode, not integrity.

## Files

| Layer | File | Role |
|---|---|---|
| DB | `db/seat_decisions.py` · `db/schema.py` · `db/tables.py` · `db/migrations.py` (`seat_decisions_table`) · `migrations/versions/0071_seat_decisions.py` · `db/agent_cleanup.py` (`AgentRef`, CASCADE) · `database.py` facade | rows, both tracks |
| Service | `services/seat_decision_service.py` | grammar + receipts, lifecycle, evidence, readers, the two shapes, the prompt block |
| Seam | `services/assignment_provider.py` (`kinds_for`, optional) | reader kinds from the private record |
| Agent-facing | `routers/seat_decisions.py` · `models.RecordDecisionRequest` · `src/mcp-server/src/tools/decisions.ts` · `access.ts` rows · `client.ts` | record / list over MCP |
| Workspace | `client_portal/seat_decisions.py` · `client_portal/router.py` · `client_portal/models.py` · `PortalAgentDecisions.vue` · `stores/clientPortal.js` | read / record / correct / close |
| Prompt | `services/platform_prompt_service.py::_seat_decisions_block` | read-into-context |
| Tests | `tests/unit/test_ent638_seat_decisions.py` (44) · `src/frontend/tests/unit/portalAgentDecisions.spec.js` (8, mounted) · `src/mcp-server/src/tools/decisions.test.ts` (5) | |

## Deferred (DEBT_INBOX 2026-09-22)

Readers per role rather than per agent; auto-record from an answered decision REQUEST
(#611); the canon-folder export (the role pack's `record-decision`, #510, reads the
MCP list — the field names already match).
