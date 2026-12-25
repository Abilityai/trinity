# /cso --diff — feature/1623-seat-schedules (abilityai/trinity-enterprise#1623)

Date 2026-12-17 · cso 1.2.3 · daily gate · diff against `84c397387` (working tree, not yet committed) · not a full run.

Scope: a seated person's schedules, and schedules whose creator lost access. In a seated person's turn, the agent's key may create a schedule recorded as that person, only while that person's seated turn is the one restricted turn running; every other standing-work route stays refused. Every run of a schedule whose creator can no longer open the agent is refused at dispatch (`/api/internal/execute-task`: the timer, Run now, the webhook, a retry), and Run now is refused up front with a 409. Turning seat reach off or on re-decides the schedule alerts at once. A creator who can no longer open the agent is not told when the owner stops their schedule. The schedule read gains `runs_as: seat` and `created_by_has_access`; the take-over is offered for two more causes; one new share query (`share_pairs`) keeps the fleet read's query count flat.

No endpoint, MCP tool, WebSocket channel, outbound call or agent-context ingress is added. One existing route (schedule create) gains a seat-turn admission, marked in the route-tier table (`seat_turn_records_person`).

## Decided with the change, not findings

- While the owner's own turn runs beside the seated person's, a schedule the key creates then is recorded as the seated person's. It never gets more access than the owner's turn already has.
- A seat that ends raises its alert at the schedule's next run, and that run already has a shared person's access.
- A suspended agent owner's own schedules keep running (the owner is never judged to have lost access to their own agent).

## Findings

| # | Sev | Conf | Status | Evidence | Category | Finding | Phase | File |
|---|---|---|---|---|---|---|---|---|
| 1 | MEDIUM | 9/10 | VERIFIED | SUPPORTED | incomplete-revocation-on-a-carve-out | A suspended admin's schedules keep running at owner tier on agents other people own | P9 (A01, A10) | `src/backend/services/turn_tier_service.py` (`_lost_access`) |

**1. Fixed on the branch.** A suspended admin was never judged to have lost access. A01 / A10 / ASI10.

```python
    if user.get("role") == "admin":
        return False
    owner = db.get_agent_owner(agent_name)
    if owner and owner.get("owner_username") == username:
        return False
    if user.get("suspended_at"):
        return True
```

The admin check comes before the suspension check, so `creator_lost_access` answers False for a schedule created by a suspended admin, and dispatch lets every run of it go ahead. The run is rated at owner tier (`_user_tier` rates any `role == "admin"` row OWNER, suspended or not), so it has the shell and the owner's tools. Any admin except the built-in account can be suspended, and suspension does not touch schedules.

Exploit scenario: an admin creates a nightly schedule on an agent someone else owns. The admin is suspended (leaves, or the account is compromised and closed). The schedule keeps running every night at owner tier on that agent, with the prompt the admin left. The owner's list shows it as a normal owner-tier schedule: no "Does not run" badge, no alert, and the take-over is refused (409 `schedule_not_restricted`, because the run rates owner tier), so deleting it is the owner's only way to stop it. The branch's docs say both that a suspended creator's runs are refused and that an admin's schedules keep running, without saying which wins. The stop notice already treats the same person as unable to open the agent (`schedule_stop_notice._creator_can_open` checks suspension first), so the two halves of the branch disagree about one account. Result mail is withheld from a suspended account (`schedule_result_email`), which is the only mitigation.

Present before the branch (no creator was checked at all before it), but the branch's new control leaves this case out. Probe: a stand-in suspended admin gives `creator_lost_access = False` and `_creator_can_open = False`. Independent verifier: CONFIRMED (Run now has the same gap; nothing in the scheduler checks suspension; no test covers a suspended admin).

Fix: `_lost_access` checks suspension before the admin case (the agent's own owner stays exempt, as stated), and `_schedule_tier` rates a suspended creator who does not own the agent as a shared person whatever their role, so the read says `creator_lost_access`, shows "Does not run" and offers the take-over. The docs now say "an active admin's". Test `test_a_suspended_admins_schedule_does_not_run` (read, Run now 409, dispatch refused) was red before the fix; reverting either half of the fix turns it red again.

Nothing open.

## Stated limits

- A read that fails lets the run go ahead at the tier it is rated (only a definite answer refuses a run; the rating itself fails closed).
- A schedule with retries set records each retry as refused the same way, up to its retry count.
- The agent's own optional pre-check hook still runs for a refused schedule before dispatch refuses it; it gets the schedule's name and message as data, and no prompt runs.
- The access answer in the fleet read is preloaded with one share query and agrees with `can_user_access_agent` on admin, owner and share; a test pins the two together.

## Decided during the run (not a finding)

The seat-turn admission was not limited to the agent's own schedules. When the agent holds the owner's `schedules.manage` grant on a sibling agent (which the grant bounds to the owner's agents), the key in a seated person's turn creates a schedule on that sibling recorded as the seated person (probe: 201, `owner_id` = the seated person; without the grant, 403). It never gets more than that person's own access on the sibling, and a person cannot be both seated and an admin, so nothing crosses a boundary. Decided: the agent's own schedules only. The fence now admits the seated turn only when the path's agent is the key's own; a sibling keeps the 403. Test `test_a_seated_turn_creates_no_schedule_on_another_agent` (with a positive control on the agent itself) was red before the change.

## Checked, nothing found

- Admission (D1): fails closed (any exception, an unnamed or finished turn, another restricted turn running, a turn that is not `(owner, seat, P)`: the 403 stands); a forged or omitted header can only lose the answer, because the named run must be running in the ledger and rate `(owner, seat, P)`. The principal is built per request (`dependencies.py`, `principal = User(...)` in `get_current_user`), so the recorded person cannot carry into another request. The route reads the person's account again (gone or suspended: 403), and `db.create_schedule` checks their access again.
- Delivery: the key keeps `_refuse_agent_third_party`, and the person meets `_enforce_delivery_target_authority`, so a seat-turn schedule can address neither the owner nor anyone else: no Workspace delivery.
- Access: Run now's 409 comes after the route's access dependency and names no person; the read's `created_by_has_access` is filled only where `created_by` already is (the owner's and the key's views).
- Failure direction: every new guard states it. Admission and the stop notice fail closed; the dispatch refusal and the cause fail open to the rated tier; the alert sync never raises.
- Output: the seat note, badge, titles and dialog texts are Vue text interpolation; no `v-html`.
- SQL: `share_pairs` is one parameterised `IN` query through SQLAlchemy.
- Guards: route censuses (static), admin-gate allowlist, auth wiring, enumeration uniformity, source-agent attribution, path-param pairing: 1043 passed.

## Coverage gaps

- `test_2996_route_census_runtime.py` errors on this host (the venv lacks `opentelemetry.exporter`); it errors the same way at the base. CI runs it.
- Phases 3, 4, 5 and 8 have no overlap with the diff (no dependency, workflow, image or agent-shipped file changed).

## Trend

First run on this branch. The previous diff run today (ent#1627, the base of this branch) closed with nothing open.
