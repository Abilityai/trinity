# /cso --diff — #5226, a suspended account and the public link (2026-12-17)

**Scope**: commits `85537e672` (fix) and `b43a763b8` (docs) against dev `bb6da4df5`: `src/backend/services/public_chat_service.py`, `src/backend/routers/public.py`, tests, docs. Not a full run: no Docker pass (the browser check runs outside it).

**Result**: 0 findings. No hypotheses. The change only narrows a door.

## What changed in the attack surface
- No route, no schema, no dependency.
- `/verify/confirm` refuses an address whose platform account is suspended, before the code is redeemed.
- Every route that takes a public-link session refuses one whose address now belongs to a suspended account, before the access gate.

## Controls challenged
| Control | How it was challenged | Result |
|---|---|---|
| One check for every session reader | an AST walk: nothing outside `db/` calls `db.validate_session` except `validate_public_session`; route by route: chat, intro, history, clear, execution stream / status / terminate (through `_visitor_execution`). The `/sessions` routes are JWT-only (`get_current_user` refuses a suspended account), the canvas route reads a JWT or a Workspace session (its own check), link info and playbooks take no session. Mutation: one reader left on `db.validate_session` | held (red) |
| Refused before the access gate | a restricted agent, a suspended address with a held session: no access request, no dispatch. Mutation: the check after the gate | held (red) |
| No oracle for a third party | a stranger's wrong code gets the same answer for an active, a suspended and an absent account; the refusal at confirm equals a wrong code's answer and counts a failed attempt; a refused session gets the expired-session answer. Mutations: other words, no counted attempt, the check after redeeming | held (red) |
| Fails closed, and says so | a failed account lookup: 503 on every route, confirm included, never admits, counts no attempt (an outage locks nobody out). Mutations: fail open, `invalid_code` on a failed lookup, a counted attempt on a failed lookup | held (red) |
| No address in the logs | the engine sets `hide_parameters=True` (`src/backend/db/engine.py`); the refusal line names the link's id, a separate random id, not the URL token | held |
| Pinned guards | `test_186_enumeration_uniformity`, `test_2996_human_only_routes`, `test_1310_auth_wiring`, `test_837_workspace_route_census`, `test_models_centralized` | 174 passed |
| Hygiene | secret patterns in `base..HEAD`, invisible or bidi Unicode in changed files, the enterprise-docs guard pattern over added doc lines | none |

## Dropped candidates
- **Timing at confirm.** The suspended refusal skips the code lookup (one indexed SELECT), the same shape as the login-policy refusal just above it on dev. The address budget allows 5 wrong attempts per 15 minutes, so a gap of about a millisecond under network jitter cannot be measured. Confidence 3/10.
- **`/verify/request` still sends a code to a suspended address.** A decision, not a gap: skipping the send would answer measurably faster. The code cannot be redeemed.
- **A suspended person who confirms the right code sees "invalid code".** That person can infer the refusal, but it is their own account state, and no third party holds the code.

## Coverage gaps
- No Docker pass (rule 8).
- Phase 3 scanners not run: no dependency change.
- Phases 4, 5, 6 and 11: no workflow, infrastructure, integration or data-store change in the diff.
