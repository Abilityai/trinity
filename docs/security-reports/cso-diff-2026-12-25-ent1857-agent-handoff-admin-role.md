# /cso --diff: fix/1857-agent-handoff-admin-tier (abilityai/trinity-enterprise#1857)

Date 2026-12-25 · daily gate · diff against `b9977ae94` · not a full run.

Scope: an admin's role no longer counts on a run that an agent's key sent. The key on the run's row decides. The rule is in `turn_tier_service`; the key is carried on the rows and predictions that dropped it; a room turn names nobody and a phone call is refused where the row cannot say that an agent sent it.

No endpoint, MCP tool, WebSocket channel, dependency, workflow, Dockerfile or schema change. New: one read of a key's scope by id.

## Findings (fixed on the branch)

| # | Sev | Conf | Status | Evidence | Category | Finding | Phase | File |
|---|---|---|---|---|---|---|---|---|
| 1 | MEDIUM | 9/10 | VERIFIED | SUPPORTED | admin-role-through-agent | A run started from a saved voice transcript dropped the key, so it was rated by the admin's role | P7 (ASI03) | `src/backend/services/brain_orb_postprocess.py` (`dispatch_postprocess`) |

**1.** An admin's agent calls agent B, B calls agent C of the same owner. C works at its owner's level for that admin and may post a transcript action on itself. The run this starts named the admin and no key, so it was the admin's own turn and the person behind the chain was lost. Now the row carries the key and is rated as a shared person, as for anyone else. Test: `test_a_transcript_run_from_a_delegated_turn_is_the_persons`, both actions.

Nothing open in this diff.

## Checked, nothing found

- Every producer that names a person: chat, task, session, fan-out, loop, A2A, reminder, schedule retry, held request, caller wake. A guard test fails when a new one names a person without the key.
- Failure direction, stated in the code: a deleted, unreadable or unknown key counts as an agent's. A sign-in grant is a person's.
- The admin's own turns, personal keys (also revoked), the system agent, events and agents the admin owns keep the owner tier.
- SQL: one new read through SQLAlchemy with a bound value. Logs carry no key.
- Secrets, addresses, hidden characters, private-feature text: none in the diff.

## Accepted

- A phone call is refused for the whole chain behind an admin's agent, also where another person's chain could place it. The call's turns cannot record that an agent asked.

## Coverage gaps

- No live check with real agents yet.
- Phases 3, 4, 5 and 8 have no overlap with the diff.

An independent reviewer read the branch and found item 1.

## Trend

First run on this branch.
