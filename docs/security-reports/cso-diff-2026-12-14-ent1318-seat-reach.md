# /cso --diff — feature/1318-seat-reach (abilityai/trinity-enterprise#1318)

Date 2026-12-14 · cso 1.2.3 · daily gate · diff against `dev` at `16f6f31a0` · not a full run.

Scope: who a turn is for, when an optional module seats a person on an agent. `services/turn_tier_service.py` (a second provider slot, the rating `(owner, seat, person)`, one rule for what the agent's key keeps), its readers in `dependencies.py`, `routers/schedules.py`, `routers/agent_config.py` and four services, the guardrails key `primary_reach` with its switch in Settings › Guardrails, and the refusal wording in the base image (`hooks/turn-tier-guard.py`, `agent_server/services/turn_scope.py`). No new route, no schema change, no dependency, Dockerfile, compose or workflow change.

## What the change opens, by decision

These are rulings recorded with the change (2026-11-20, 2026-11-21, 2026-12-14), not findings:

- A person seated on an agent, who can also open it, gets the agent working in full inside its container: the shell, the MCP servers the owner added, a Gemini, Codex or OpenCode turn, on a direct turn, a Workspace turn, a run of a schedule they created and every agent-to-agent hop. Default on; the owner turns it off per agent.
- A turn with the shell can read the agent's own key. During the seated turn that key is fenced by the turn's id and by the ledger of running turns. Used without the turn's id after the turn has ended, or from a process the turn left running, it reaches what the agent's key always reaches: this agent, the agents it may call or created, and the routes its capability grants open. Admin gates refuse agent keys and the grant routes (sharing, keys) take a person. A run it dispatches that way is recorded for the agent's owner. The switch's own text says that on means the owner trusts this person with what the agent can reach.
- The same turn can read and edit the agent's own home: its instructions, skills, `.env` and `.mcp.json`. An edit stays and steers later turns, the owner's included. A user-scoped key kept in that `.env` is readable too.
- Gemini, Codex and OpenCode ask once, when the turn starts; a seat removed or the switch turned off takes effect there at the next turn. The Claude Code hook asks before every command.
- While a seated person's turn runs, the owner's own concurrent runs on that agent are fenced and read narrowed too.
- Three schedule texts still describe the rating before seats (the `runs_as` reason, the create dialog's note, take-over's "not restricted"). Display only: the run itself is rated by the rule above.
- With the switch off, the managed-hooks refusal and the path and search refusal say the shared-person text; the shell, MCP and runtime refusals say the owner turned it off.

## Findings

Nothing open. Five findings came out of the pre-commit reads and are fixed on the branch.

| # | Sev | Conf | Category | Finding | State |
|---|---|---|---|---|---|
| 1 | MEDIUM | 8/10 | seat-reach-on-system-agent | The built-in system agent's key is `system` scope: it passes the admin gates and no turn fences it. A seat there would have opened the shell beside that key (`src/backend/services/turn_tier_service.py`) | fixed on branch |
| 2 | MEDIUM | 8/10 | setting-gate-read-apart-from-write | "Changing the switch takes a signed-in session" was judged on one read and written on another, so a key repeating an echoing save could land `on` between the two as the owner switched off (`src/backend/routers/agent_config.py`) | fixed on branch |
| 3 | LOW | 8/10 | stale-echo-of-a-security-setting | Every save from Settings echoed the switch as it was when the form opened, so a tab opened earlier wrote an older `on` back with a valid session (`src/frontend/src/components/GuardrailsPanel.vue`) | fixed on branch |
| 4 | LOW | 8/10 | unreadable-setting-dropped-to-default | A stored value that is not a boolean reads as no reach, but any save that left the key out dropped it, and absent means on (`src/backend/services/tool_access_profiles.py`) | fixed on branch |
| 5 | LOW | 8/10 | consent-text-overstated-the-fence | The switch's help text and the user docs said the agent "cannot change its instructions or credentials" in that turn. That holds for what it asks the platform to do, not for its own files, which the shell edits (`GuardrailsPanel.vue`, `docs/user-docs/`) | fixed on branch |

Exploit path for 1, before the fix: an admin shares the system agent with a person who is not an admin and seats them on it (two admin acts, neither of which reads as "make this person an admin"); that person asks the agent to print its environment; the key it prints is accepted by every admin-gated route. Fix: a seat gives no reach on the system agent, whatever the switch says, and an answer to "is this the system agent" that cannot be read counts as yes. The refusal there does not blame the switch.

Fix for 2: the gate is run inside the save, against the row the save replaces, and the write is a compare-and-set on that same row. A stored value that is not a boolean now takes a session to set. Fix for 3: only the switch itself sends the key; every other save leaves it out and the backend keeps what is stored. Fix for 4: a save that leaves the key out keeps whatever is stored. Fix for 5: the text says "cannot use Trinity to change…" and names the files the shell reaches.

Each fix has a test, and removing the fixed line turns that test red (run by hand in a scratch copy; 31 mutations over the change, each with a named red test).

## Checked and clean

- **P2 Secrets**: every added line scanned for key prefixes, private keys, addresses and non-placeholder emails: none. The public-docs guard pattern replayed over the added lines: 0 hits. The public text names the generic seam (an optional module may register a provider); the seat design is not in this repo.
- **P3 Supply chain / P4 CI**: no overlap (no dependency, lockfile, image base or workflow change), recorded as not applicable.
- **P5 Infrastructure**: the base image changes are refusal strings and one reason code; an image built before this follows `tier` and `shell` exactly as before, so reach does not depend on a rebuild. No vendored policy mirror is touched.
- **P6 Agent-key boundaries**: the turn-tier route is unchanged (the agent's own key, path self-match). No webhook, internal-router or A2A change.
- **P7 ASI03 identity and privilege**: the agent's key in a seated turn is refused every owner-tier row and every standing-work row of the route census, by the turn's header and by the ledger, through `get_current_user`, `assert_agent_owner` and the Files tier (parametrised over `services/agent_route_tiers.json`, so a new row is covered when it is added). Reads are narrowed to the person; the by-id reach opens only the turn's own row and the runs it started. A key cannot run a seated creator's schedule now. Changing the switch refuses every key scope, an unknown one included.
- **P7 ASI07 inter-agent**: the provider is asked with (person, this agent) only. Owning the calling agent, or a permission edge between two agents, lifts nothing on the callee; a hop rates the person again on the callee, and a seat without access changes nothing in either direction of the delegation clamp.
- **P7 ASI10 rogue agents**: standing work (schedules, loops, reminders, event subscriptions, agent creation with instructions) stays closed to a seated turn, so a seat cannot be turned into unattended owner-tier work through the platform.
- **P7 ASI01 / ASI09**: no new ingress into an agent's context; the one new owner-facing text is plain text (finding 5 corrected what it claims).
- **P8 Agent-shipped supply chain**: no skill, template, plugin or `.mcp.json` change; hidden-character scan of the changed text files: 0.
- **P9 A01**: no route added, so the route census, the human-only route baseline and the enumeration-uniformity guard are unchanged and green in the guard run. The inline access-check guard lists the two new readers of `can_user_access_agent` with their reason (both rate the person a turn is for, never the requesting principal).
- **P9 A10 failure direction**, stated at each new guard: the provider's answer (only `True` counts; a raise is no), the switch (`True` / `False` / unreadable, where unreadable gives no reach and claims nothing), the access check (only `True`), the system-agent check (only `False` clears it), the session gate (refuses on write). `reason: seat_reach_off` chooses words, never whether to refuse; the image ignores it unless the tier is already `share`.
- **P10 STRIDE (delta)**: Spoofing: none (no new credential or header). Tampering: the agent's own files, by decision above. Repudiation: a run dispatched without the turn's id is recorded for the owner, by decision above. Information disclosure: the key and `.env`, by decision above; execution reads narrowed. DoS: none. Elevation: findings 1 and 2, fixed.
- **P11 Data**: no new store. One boolean in the existing per-agent guardrails object; no migration on either track.

## Verification

- New tests: `tests/unit/test_ent1318_seat_reach.py` (446), `src/frontend/tests/unit/guardrailsSeatReach.mount.spec.js` (10, mounted), new cases in `test_ent926_runtime_turn_scope.py` and `test_ent926_turn_tier_hook.py`.
- Pinned guards and related suites on the final tree: 402 files, 17,370 passed. The failing ids are the audit host's known local ones (the hook suite and the app-import guards under Coverage gaps); the one id that differs from the merge-base is an order-dependent test, reproduced on an untouched copy of the merge-base.
- One full unit run on the branch before the review fixes: 47,058 passed; no failure caused by the change (the ids that differ from the merge-base are an order-dependent test pair and a timing-based test, each reproduced on an untouched copy of the merge-base).
- `scripts/ci/check_sync_on_loop.py`: holds.
- Verifier: findings 1, 3, 4 and 5 were raised by an independent fresh-context read of the diff against the stated requirements and confirmed by reading the cited lines; finding 2 was found by the producer and challenged in context (`verifier: sequential`), then pinned by a test that is red on the old shape.

## Coverage gaps

- No image was built: the refusal wording in the image is covered by the two `test_ent926` suites only. The hook suite needs Linux `/proc`; 45 of its cases fail on the audit host at the merge-base too, so CI is the proof for the hook.
- Guards that import the assembled app (runtime route census, ops-write sweep, human-only refusal audit) could not run on the audit host: a Python package is missing there, at the merge-base too. The diff adds no route. CI runs them.
- The optional module's provider is in a private repository and not in this diff. Without it nothing in this change is reachable: no provider is registered and every rating is as before.
- gitleaks over full history and zizmor: not run (diff mode; P2 ran over the diff, P4 has no overlap).
- No live end-to-end run was part of this audit.

## Trend

Diff run: no trend. Prior reports on this surface: `cso-diff-2026-11-11-ent1216-wake-standing`, `cso-diff-2026-11-27-4173-turn-reads-own-runs`. The by-id reach reviewed there is the same code path; this change widens who is held to a person by it, not what it opens.
