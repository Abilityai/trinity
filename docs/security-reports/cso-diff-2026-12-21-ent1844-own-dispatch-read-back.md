# /cso --diff — fix/1844-agent-key-viewer-tier, the read-back (abilityai/trinity-enterprise#1844)

Date 2026-12-21 · cso 1.2.3 · daily gate · diff `d16fe16d2..276e91c60` (the read-back commits only) · not a full run.

Scope: on an agent of another owner, an agent's key is narrowed to the runs its owner started. A run the agent dispatches in a member's or a delegated turn records that person, so the agent could not read back what it had just started. The change lets such a key open, by id only (execution detail, log, live stream, fan-out batch), a row that names the key's agent AND carries the key's own id, decided before the row is read and never during a narrowed turn. Lists are unchanged.

## Findings

Nothing open. One was found while auditing and is fixed on the branch.

| # | Sev | Conf | Category | Finding | State |
|---|---|---|---|---|---|
| 1 | LOW | 9/10 | credential-id-read-without-grant-check | The three new readers of a run's key column (`own_dispatch_reach`, `row_is_own_agents_dispatch`, the fan-out `dispatched_with` filter) were missing from the census of that column's readers (`tests/unit/test_ent1752_run_key_readers.py`), which failed on them. The column also holds sign-in grants (`signin:<hex>`). A grant can never equal a key's id (a key id has no `:`), so nothing opened; the readers now refuse a grant explicitly and are listed, with a test | fixed on branch |

Exploit path for 1: none reachable. It would need a key row whose id is a grant string, which the key table refuses. Recorded because the census exists to keep a grant from ever being read as a key's id, and a reader outside it is how that guarantee erodes.

## Checked and clean

- **Who may open what.** Both columns the rule matches are written at dispatch from the authenticated principal: the key id from the key lookup, the agent name from the key or from `X-Source-Agent` only when it equals the key's own agent (`resolve_source_agent`, 403 otherwise). No route takes either from a body or a header on its own. Writers that copy both columns onto a new row (a schedule's retry, a reminder's fire, a loop's iteration, an approved replay of a gated request) copy from a request this same key sent, onto the same target. A replay that runs as the approver's own turn drops both. Platform writers that record an agent's name record no key id and never match.
- **Reused names and renames.** A key id is `secrets.token_urlsafe(16)` and never reused. A deleted agent's name can pass to another agent, and a run's source agent is never re-keyed, so a name alone would have opened the old agent's runs to the new agent's key; the key-id compare closes it (test: delete, move off the name, re-register for another owner, re-mint). A key moves with its agent on rename while the run keeps the old name: such a run is not read back (stated limit, pinned).
- **Narrowed turns.** The reach is None whenever `acting_turn_user_id` names a person: a shared or seated person's turn running on the key's agent, or a header naming one. The header can only narrow.
- **Other principals.** The reach needs `mcp_scope == "agent"` and a key id that is not a sign-in grant. Person, user-key, system, ops, connector, sign-in and portal principals gain nothing.
- **Enumeration (trinity-enterprise#978).** The reach is computed before the row or batch query in all four readers and depends only on the principal. A refused row and an unknown id give the same status, body and number of queries (tested on detail and log).
- **Failure direction.** Every lookup in the reach fails closed (None, logged at WARNING). `agent_key_is_share_viewer` fails toward the share tier, which at most grants the key's own dispatches, a subset of the full view.
- **Logging.** A granted read is logged (INFO when the answer carries a transcript, else DEBUG) with the agent, row and target; the key id is never logged.
- **Lists.** Only the four by-id readers call the helpers (AST pin). `dispatched_with` applies only inside the narrowed branch.
- **P2 Secrets**: the added lines scanned for key prefixes and emails: none. **P3**: no dependency change. **P4**: no workflow change. **P5**: no image, compose or migration change. **P7**: no new text enters an agent's prompt; the `get_chat_history` description sentence changed to match the behaviour. **P8**: no shipped agent file changed. **P10 STRIDE (delta)**: Information disclosure: by design, outside a narrowed turn the key reads on the target a run its agent sent during a shared person's earlier turn, including that person's email on the row; the key's owner already sees that person's turns on the key's own agent, and the target's owner shared the target with that owner. Elevation: none. **P11**: no new store.

## Verification

- Red first: 32 of the first 57 new tests failed before the fix; 61 pass after it.
- Hand changes: 12 at the lines that apply the rule (each reader's call, the narrowed-turn condition, each compare in the helper and in the fan-out WHERE, the three grant checks), each red, each undone from a copy. The share-tier condition is equivalent by construction through the routes.
- Pinned guards that read what the diff touches, 140 files in one process: every red is environmental (missing venv modules, macOS `timeout`, the mounted private module), checked against an untouched copy of the round's base; the census red above was the one real red.
- Verifier: an independent fresh-context read given the code and the invariants, not the producer's conclusions. It could not refute the claim.
