# /cso --diff — feature/1622-seat-reach-kinds (abilityai/trinity-enterprise#1622)

Date 2026-12-15 · cso 1.2.3 · daily gate · diff against `dev` at `6d4907c4b` · not a full run.

Scope: an access change in two halves. The public half is one rule, `dependencies.acting_turn_reach` (which reads by id an agent's key keeps for a seated person's turn while another turn runs), the texts of the owner's switch in two components, docs and tests. The optional module's half was read with it: its seat provider now answers for more seats than before. Its design is recorded with the module, not here.

## What the change opens, by decision

Rulings recorded with the change (2026-12-04, 2026-12-15), not findings:

- People an optional module already seats on an agent gain the reach of abilityai/trinity-enterprise#1318 when the instance is upgraded, for every seat the module now counts. Everything the 2026-12-14 report lists as opened by decision applies to them: the shell, the agent's own key, the agent's own files. The release note names who gains it and the owner's per-agent switch, which only a signed-in session can change.
- While another PERSON's turn runs on the agent, a seated person's turn keeps the reads by id it has when it runs alone: its own row, the runs it started, and on the detail read the result (never the transcript) of a run the agent dispatched for that person in an earlier turn.
- While two seated people's turns overlap, one can read by id what the other's turn opens, by sending that turn's id with the agent's key from the shell. Both already read the agent's home through the shell.
- Unchanged: a running turn with no platform person (a visitor's, an email-only client's) closes those reads; the lists, the person's own earlier turn and an earlier fan-out batch stay closed in any overlap; a seated turn running still closes a shared person's and a visitor's reads by id.
- Recorded, and true since abilityai/trinity-enterprise#1318: the asking turn of an ask is the one the raising request named, and a turn with the shell can name another turn running on the agent. A seated person's turn can therefore raise an ask in another running turn, and the owner's or an admin's answer then continues it as that turn.

## Findings

Nothing open. An independent read of the diff raised three; two are fixed on the branch and the third was closed by taking the change out.

| # | Sev | Conf | Category | Finding | State |
|---|---|---|---|---|---|
| 1 | MEDIUM | 9/10 | fail-open-on-a-failed-lookup | The seated arm read the turn's own person apart from its rating. When that one read failed, `others - {None}` dropped a visitor's running turn from the count and the reads by id opened beside it (`src/backend/dependencies.py`, `acting_turn_reach`) | fixed on branch |
| 2 | LOW | 9/10 | reach-wider-than-its-description | In an overlap the reach also answers the result of a run dispatched for the person earlier. The docstring, the docs and one test (a row of the wrong shape) said it opened the turn's own row and the runs it started, and nothing else | fixed on branch: kept open by decision, named, pinned on both sides |
| 3 | HIGH | 8/10 | identity-moves-through-an-answer | A draft change let a seated person's answer to an ask continue a seated colleague's turn. The wake is rated as the asker, so it reads the asker's rows and its calls carry the asker, under the answerer's text. With the recorded limit above, a seated person could raise an ask in a colleague's running turn, answer it themselves and get a turn running alone as that colleague (`src/backend/services/turn_tier_service.py`, `person_may_continue`) | removed from the branch |

Exploit path for 1, before the fix: a seated person's Workspace turn and a visitor's turn run on one agent, and the visitor's turn has the shell (the owner's visitor switch). The visitor's turn sends requests with the agent's key and the seated turn's id. Normally the visitor's own running turn closes every read by id. At a moment when the account lookup for the seated turn's person fails while its rating has already succeeded, the count no longer holds the visitor's turn, and the request reads the seated person's turn and the runs it started. It needs a transient failure of one lookup at that moment. Fix: the seated arm also requires the turn's own person to be the one it is rated for, so a person that could not be read opens nothing. The test fails each single lookup in turn (a Workspace turn, a schedule run, a wake) beside a visitor's turn; it was red before the fix and is red again with the check removed.

Finding 2 is a documentation and test defect, not a wider door than decided: the ruling is that a seated turn's reads by id are what they are when it runs alone. The test now uses a row of the right shape and pins both sides, at the function and through the route: beside another person's turn the result answers; beside a visitor's turn it does not; the log and another person's run never do.

Finding 3 never reached `dev`. `person_may_continue` on the branch is byte-identical to `dev`. What stays are tests that pin today's answer for a seated answerer (every who-asked / who-answered cell, the call site, the canceller, end to end on a real database): putting the draft line back turns six of them red. The reads half of the finding was shown by the draft's own passing test (the wake's view was the asker's); the calls half was read in `turn_origin_user_id` and not executed.

## Checked and clean

- **Who gets the shell at upgrade (asked by name).** The provider's answer counts only as a strict `True`; a raise, a non-boolean, a suspended person, a person who cannot open the agent, the switch off or unreadable, a seat on another agent and the system agent all rate a shared person. The module's tests go through its real registration, one case per seat it counts and one for the seat it does not, and each kind was proved by removing or adding it. The grant itself is the ruling above.
- **A forged turn id in an overlap (asked by name).** Who can send which id: a shared person's turn has no shell and can send only its own; a visitor's turn may have the shell, has no platform person, and therefore closes the seated arm whatever the visitor switch reads; a seated turn naming a shared person's turn is rated as that turn, so the arm is not taken and the id opens nothing; a seated turn naming a seated colleague's turn opens what that turn opens (the ruling). An unreadable ledger, a finished id and any single failed lookup close it.
- **An answerer known by email alone, also one a delegate key's session stands for (asked by name).** Nothing in this diff changes what an answer wakes. For the record, the Workspace chat door already rates a signed-in email by its account, so a session for a seated person's email is rated seated when it chats; that is abilityai/trinity-enterprise#1318's behaviour and is unchanged.
- **P2 Secrets**: every added line of both halves scanned for key prefixes, private keys, addresses and non-placeholder emails: none (one placeholder Redis URL on a closed local port, in a test). The public-docs guard pattern replayed over the added public lines: 0 hits. The public text names the generic seam and, in the owner's help text and user docs, the seats that text needs.
- **P3 Supply chain / P4 CI**: no overlap (no dependency, lockfile, image base or workflow change).
- **P5 Infrastructure**: no image, compose or vendored-policy change. No migration on either track; the stored switch key is unchanged.
- **P6 Agent-key boundaries**: no route, webhook, internal-router or A2A change.
- **P7 ASI03 identity and privilege**: no route added or reclassified; the admin gates and the standing-work fence for a seated turn are untouched. **ASI07**: who a dispatched run carries is unchanged. **ASI01 / ASI09**: no new ingress into an agent's context; the changed owner-facing text is plain text.
- **P8 Agent-shipped supply chain**: no skill, template, plugin or `.mcp.json` change; hidden-character scan of the changed text: 0.
- **P9 A01**: the four by-id readers are still the only callers of the reach (the AST guard is in the run). **A10 failure direction**, stated in the docstring: the function fails closed on any exception, on an unreadable ledger, and on a person that cannot be read.
- **P10 STRIDE (delta)**: Spoofing: none new (no credential, no header). Information disclosure: the seat-to-seat read, by decision. Elevation: none; a seated turn's tier, shell and fence are as before. Repudiation: a granted read by id is logged with the turn the request presented, as before.
- **P11 Data**: no new store.

## Verification

- New and changed tests: 89 new cases in three files (`tests/unit/test_ent1318_seat_reach.py`, `test_4173_turn_reads_own_runs.py`, `test_ent1225_continuation_tier.py`: 693 cases, all passing), two new cases in a mounted frontend spec (`guardrailsSeatReach.mount.spec.js`) and one more assertion in `peerSkillGrants.spec.js`, and the optional module's own tests for its half.
- Proved by breaking the line each guards, files restored from copies: the overlap line four ways (the old check restored: 15 red; exempt for every held turn: 11; a turn with no person counted as a person: 13; the person check removed: 2); the draft continuation line put back: 6 public pins red.
- One full unit run on the final tree: 47,285 passed, 141 failed, 101 errors, 150 skipped, 8 expected failures. No failing id is in a file the diff touches. The 242 failing ids sit in 33 files; those files were then run on an untouched copy of `dev` with the same private pin and on the branch, and the failing sets are identical (241 ids each, none only on the branch). Three ids of the full run pass in both of those runs: they depend on test order (two in `test_4175_sqlite_to_postgres.py`, one in `test_ent873_signin_client_ip.py`).
- After the branch took the latest `dev` (no conflict): the pinned guards and the related suites, 347 files, were run twice on the branch with CI's flags and once on an untouched copy of the new `dev`. 15,598 passed on the branch. The failing sets match the copy's, except that each branch run had one different Alembic test red with `alembic.op` unset (`test_ent962_person_memory_owner_view.py` in the first run, `test_3010_autosync_toggle.py` in the second). Neither repeated, both pass alone, and the diff touches no migration code: an order-dependent failure of the parallel run. The copy has two more reds of its own because it is not a git checkout.
- `scripts/ci/check_sync_on_loop.py`: holds. Frontend unit run: 9,621 passed; four files fail on the audit host only and none is touched by the diff.
- Verifier: findings 1 to 3 were raised by an independent fresh-context read that was given the two functions and the invariants, not the producer's conclusion. Each was confirmed against the cited lines, and finding 1 was reproduced by a failing test before the fix.

## Coverage gaps

- No image was built: the diff changes no image. Image-internal checks did not run.
- The calls half of finding 3 was read, not executed; the change it concerns is not on the branch.
- The audit host's own failures (guards that import the assembled app against a stale virtualenv, hook tests that need Linux `/proc`, pin-parity tests, timing tests) are the same on the untouched copy of `dev`; the pull request's CI regression diff is the authority for them.
- The order-dependent Alembic failure named under Verification was not bisected.

Totals: 0 critical, 1 high, 1 medium, 1 low; open 0 (2 fixed on the branch, 1 removed from the branch). Diff run: no trend.
