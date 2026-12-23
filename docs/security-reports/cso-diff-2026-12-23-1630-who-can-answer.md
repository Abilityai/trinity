# /cso --diff — who can answer an approval, whose turn withdrew it, and account labels (2026-12-23)

**Scope**: branch `feature/1630-asks-who-can-answer` against dev `f0d33b665` (abilityai/trinity-enterprise#1630, abilityai/trinity-enterprise#1632, abilityai/trinity-enterprise#1670): the approval reader, the skill gate, `withdraw`, the writers of a turn's person, the queue pages, one migration. Not a full run.

**Result**: 4 findings, all fixed on this branch before the first push. 0 open.

## What changed in the attack surface
- No new route and no new dependency. One nullable column, `operator_queue.ended_for`.
- An approval that used to reach everybody with access is now fenced to a primary, the owner or an approver, or is refused.
- The MCP `withdraw_ask` tool sends the turn header the other ask tools already send.

## Findings (fixed)
| # | Sev | Conf | Evidence | Finding | Where |
|---|---|---|---|---|---|
| 1 | MEDIUM | 9/10 | SUPPORTED | A removed approver goes on deciding an approval or a gated skill they stood in for: a change of an approver seat did not move the asks waiting on `primary` | `ask_service.py::readdress_role and its callers` |
| 2 | LOW | 8/10 | SUPPORTED | A failed read of the owner's account was taken as "the owner has no email", so the decision went to the next person | `role_addressing.py::_owner_gap` |
| 3 | LOW | 8/10 | SUPPORTED | Three more readers took an email-shaped username for an address: per-person memory (two) and the inbound A2A allow-list | `memory_service.py::_person_email, ::_rated_as_the_addressee; routers/a2a.py::_authorize_inbound` |
| 4 | LOW | 6/10 | SUPPORTED | The seats of a waiting gate card were read twice; emptied in between, the owner's own request could land on the owner without the stand-in mark | `skill_gate_service.py::waiting_audience` |

- **1. Scenario.** The seat is taken from an approver while an approval waits on them for an empty primary seat; the agent is still shared with them; they answer yes and the action runs. **Fix:** every change of an approver seat now runs the same re-address pass. Pinned by a test that fails without it.
- **2. Scenario.** One database error during a raise hands the approval to a seated approver instead of saying "try again". **Fix:** the owner is read again, and an error or an address found there is "try again". Pinned by a test that fails without it.
- **3. Scenario.** An account with no email, named like a colleague's address, reads that colleague's memory scope or passes an allow-list entry written for them. It needs an administrator to have created such an account. **Fix:** the email only; else the account id. Pinned by a test that fails without it.
- **4. Scenario.** The primary seat empties between two reads during a re-address. **Fix:** one read decides. Pinned by a test that fails without it.

## Controls challenged
| Control | How it was challenged | Result |
|---|---|---|
| An agent key on respond, cancel, bulk-cancel and readdress | refused before any other check | held |
| Forging the seat marker or `ended_for` | the context key is stripped at both ingest doors; the column has no request field, and the turn header counts only for an agent key and a running turn of that agent | held |
| Raw `ended_for` leaving the API | absent from both machine allowlists and the Workspace projection; the name goes to the owner, an admin or that person. Mutations: the allowlist, the viewer check | held (red) |
| A seat change against an answer | the compare-and-set compares the addressee and the audience | held |
| The fence when nobody can answer | the stamp stays with an empty audience; an admin and the removed person are refused. Mutation: the stamp dropped | held (red) |
| An admin with no email, or with an email-shaped username | no address, so never the addressee; still answers by role. Mutation: the fallback restored | held (red) |
| Unreadable seats or access | "try again" on an approval, a gate, a gate save and a workflow step. Mutations: each unreadable arm | held (red) |
| Own request of a stand-in | excluded at raise, at re-address and at the last check. Mutations: each of the three | held (red) |
| Refusal texts | name roles and the agent, never a person or an address | held |
| Migration | one nullable column, both tracks, one head, upgrade parity | held |
| Hygiene | secret patterns, emails, host paths and invisible Unicode over the added lines; the docs guard pattern over added doc lines | none |

**Independent verifier**: two fresh-context readers were given the diff and the stated intent, not this run's conclusions. Findings 1 to 4 are theirs, each checked against the code before the fix.

## By decision
- An agent's request and a schedule's run count as nobody's own request, by decision: the owner may approve what an agent of theirs, or their own schedule, asks for while they stand in. A connector client and an unverified channel sender are not matched to an account either.

## Dropped candidates
- **A person seated with no email reads as nobody.** The seat reader has always left them out because they cannot be reached; the owner, else an approver, decides. No outsider gains a decision.
- **A failed seat read while a primary is removed leaves the agent's own ask with them.** A gate card goes to nobody instead. They must still have the agent shared, and an admin can re-address it. A stated limit.
- **A gate card stays with the old person when the new primary cannot open the agent.** Older behaviour, now closed in this branch: on any change of the seats a waiting gate card leaves the person taken out, also on a gate put to `approver` or a role, and also when nobody could answer a fresh request (`waiting_audience`, `readdress_gate_cards`).

## Coverage gaps
- No Docker pass and no request through a running instance.
- Phase 3 scanners not run: no dependency change. Phases 4, 5 and 6: no workflow, infrastructure or webhook change in the diff.
- A private module changed in the same pair was read in the same run; its findings are recorded with it.
