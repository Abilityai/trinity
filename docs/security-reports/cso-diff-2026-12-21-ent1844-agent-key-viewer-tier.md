# /cso --diff — fix/1844-agent-key-viewer-tier, the whole branch (abilityai/trinity-enterprise#1844)

Date 2026-12-21 · cso 1.2.3 · daily gate · diff `origin/dev...HEAD` (merge base `7ee90432d`, every round of the branch) · not a full run.

Scope: an agent's key was rated by what kind of key it is, never by whose, so it had the full view (the key tier) of every agent it could reach. The branch rates it by whose it is: the full view on its own agent, and on another agent only when that agent is recorded to the key's owner and the key may reach it (a call permission, an agent it created, an admitted capability). Everywhere else it reads at the share tier. The same rule reaches the two fleet lists, the Files tier, the session-by-id gate and two MCP tool descriptions. By id only, the key also reads back a run its own agent dispatched with this key. That part has its own report, `cso-diff-2026-12-21-ent1844-own-dispatch-read-back.md`, and is summarised here.

## Findings

Nothing open. Three were found across the branch, and all three are fixed on it.

| # | Sev | Conf | Category | Finding | State |
|---|---|---|---|---|---|
| 1 | LOW | 9/10 | credential-id-read-without-grant-check | Found in the read-back run. The three new readers of a run's key column were missing from that column's census (`tests/unit/test_ent1752_run_key_readers.py`). A sign-in grant can never equal a key's id, so nothing opened. | fixed on branch (`276e91c60`) |
| 2 | LOW | 9/10 | agent-facing-text-accuracy | The `get_chat_history` and `get_agent_logs` descriptions are read by the calling agent before it calls. They said an agent's key reads only "on an agent of the same owner that it may call" and is refused everywhere else. They left out an agent the key's agent created, and did not say that the system agent never counts as the owner's. They were also wrong in one case: on an agent that keeps each person's conversation apart (a pull pilot), the history route answers the caller's own conversation before the tier is asked, so "refuses" was not true there. | fixed on branch (`5065845a1` test, `a267a587f` fix) |
| 3 | LOW | 9/10 | fail-direction | An agent key's reach comes from the database, so the roster read in the fleet helper (`viewer_own_rows`) was a new read on that key's fleet lists, and nothing caught a failure there. A failed roster read raised out of `GET /api/executions` and the activity timeline as a 500, while the branch states that anything unreadable reads as the lower tier. | fixed on branch (`be9c97a73` test, `9b7bc40db` fix) |

Exploit path: none for any of the three.
- Finding 2 is text. A calling agent could skip a call that would work, or expect a refusal it does not get; neither widens access.
- Finding 3 failed closed (no rows). It is an availability defect, recorded because the branch states the opposite.

## Checked and clean

- **The rule only narrows.** Before this branch, `agent_viewer_tier` gave a key SHARE in a shared person's turn and KEY otherwise. The branch adds one more way to reach SHARE, decided before KEY, and changes no other branch, so the set of KEY answers can only shrink.
  - `agent_principal_name` is None for the system, ops, ops-write and connector keys (`agent_name` is set only for scope `agent`), so they return before any lookup.
  - A sign-in principal stays at its tier.
  - `owner_owns_agent` compares the recorded `owner_username` and excludes the system agent; it never looks at the role.
- **Every consumer of the tier.** No SHARE branch grants more than KEY:
  - the schedule webhook gate: KEY passes, SHARE passes only as the schedule's creator;
  - the creator field: hidden at SHARE;
  - the conditional webhook write: SHARE binds the creator, which is stricter;
  - the two model-level checks: they compare only with `VIEWER_OWNER`, so they are unchanged;
  - `viewer_row_scope`: SHARE gives a user id, KEY gives none. It is a filter within the route's agent, never an identity for a write;
  - `assert_not_share_viewer`: it only refuses.
- **Files.** In `_decide`, READ is the same at both tiers. LIST refuses SHARE in more cases. WRITE and DELETE refuse SHARE on the instruction, skill and code classes, a superset of what they refuse KEY.
  - A probe over 1,200 combinations (24 path names, absolute and relative, × 4 verbs × lock sets) found none where SHARE is allowed and KEY is refused.
  - A key admitted by `instructions.manage` or `skills.manage` keeps KEY, because the capability is recorded before the tier is computed.
- **Fleet lists.** The own-rows clause is ANDed in SQL with the key's reach, so the exemption list can never add an agent. The system agent is never exempt; the key's own agent always is.
- **Sessions by id.** `assert_owns_or_admin` now asks `is_fleet_admin`, which differs from `role == "admin"` only for an agent's key.
  - Admin persons, the system key, ops keys, admin-owned connector keys and admin sign-ins keep the session-by-id read; nobody gains it.
  - Every caller turns a refusal into a 403 or 404, or a refused socket.
- **Stopping a run.** Unchanged, and the check is older than this branch: `terminate_agent_execution` asks `agent_may_reach(..., manage=True)` before the row scope, and that check already refuses an agent's key on an agent it does not manage.
- **Enumeration.** Every handler that reaches the new lookups sits behind the uniform-404 agent dependency or behind `assert_agent_access`. A 403 `owner_tier_path` against a 200 only tells the caller whether its own owner owns an agent it can already reach.
- **Failure direction.**
  - `agent_key_is_share_viewer` answers SHARE when a lookup fails, the name is missing, the owner has no username or the target has no owner record.
  - `own_dispatch_reach` answers None.
  - A failed fleet roster read now narrows (finding 3).
  - In `getattr(current_user, "mcp_scope", None) != "agent"`, an absent attribute leads to the refusal, not the privilege.
- **The read-back.** Covered in the read-back report: by id only, both columns must match, it is decided before the row is read and never during a narrowed turn, a grant never matches, and a granted read is logged without the key id.
- **Other phases.**
  - P2 Secrets: the added lines were scanned for key prefixes, emails, private names and paid-module tokens (the enterprise-docs guard pattern): none. A hidden-Unicode scan of the added lines found none.
  - P3: no dependency or lockfile change.
  - P4: no workflow change.
  - P5: no image, compose or migration change.
  - P7: no new text enters an agent's prompt; two tool descriptions changed (finding 2).
  - P8: no shipped agent file changed.
  - P10 STRIDE (delta): Elevation of privilege: none, every change narrows. Information disclosure, accepted by ruling: outside a person's turn, the key reads by id a run its agent sent during a shared person's earlier turn, including that person's email on the row. The agent sent that run itself and received its answer at the time.
  - P11: no new store.

## Verification

- **Red first.**
  - The tier rule: 46 of 222 cases in the unit file and 13 of 26 in the real-route file were red on dev, as were 2 of 6 MCP cases.
  - The read-back: 32 of its first 57 cases were red before the fix.
  - This run's two fixes: 2 MCP cases and 1 unit case were red before each fix.
- **Hand changes:** 29 in all: 16 for the rule, 12 for the read-back, and one for the roster (making a failed read give the full view). Each turned a test red and was undone from a copy.
- **After merging dev `7ee90432d`:**
  - 1591 tests over the tier files and their neighbours passed.
  - 1268 tests over the admin-gate, human-only-route, enumeration, source-agent, agent-route census, agent-reach and protected-path guards passed.
  - 158 files that read the fleet helper or scan broad excepts: every red is either a module missing from the local venv (`opentelemetry.exporter`, or the memory service's import) or a red that disappears when the file runs alone or after this branch's own test files. None is in the branch's code.
- **Verifiers:** two independent fresh-context reviews, each given the code and the invariants but not the producer's conclusions: one for the read-back, one for the tier rule and its consumers. Neither could refute the claim.

## Coverage gaps

- The full pinned-guard set and the full unit run with CI's flags wait for the heavy-run turn.
- No check against a running stack.
