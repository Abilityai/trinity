# /cso --diff — #5173, the turn-tier guard through a backend restart (2026-12-17)

**Scope**: commit `10e44a048` against dev `8b16b46ff`: `docker/base-image/hooks/turn-tier-guard.py`, `managed-settings.d/60-turn-tier-guard.json` (timeout 30 → 90 s), tests, docs. Not a full run: no Docker pass (the image rebuild is part of the eyeball).

**Result**: 0 findings. No hypotheses.

## What changed in the attack surface
- No route, no schema, no dependency. One new piece of on-disk state in the agent container: `/logs/turn-tier/<sha256(agent, run)>.json`.
- One deliberate widening: during an outage, a run the platform rated owner with the shell in the last 15 minutes keeps that rating, after 10 s of no answer. Any later answer that is not the owner's removes the note.

## Controls challenged
| Control | How it was challenged | Result |
|---|---|---|
| A shared person cannot write a note | the real hook, owner and share answers, Write / Edit / MultiEdit / NotebookEdit on a note path; the shared policy on `/logs/turn-tier/*`, including a dotdot path | refused (`owner_only_path`, `protected_path`) |
| A forged or foreign note does not count | 25 call-site mutations, each turning a test red: run, agent, age, future time, size, second name, link, linked folder, a share answer writing a note, a reuse refreshing it | held |
| No path fails open | worker exception → refusal; unreadable note → no note; the hook leaves through `os._exit` with exactly 0 or 2; the 90 s registration outlasts the longest wait (Claude Code lets the tool run on a hook timeout or crash) | held |
| No secret in new state or logs | note = agent, run, two times; `turn_tier_reused` = an age, no event kind, never forwarded | held |

## Dropped candidates
- **An owner-tier turn writes a note for another run.** Every owner-tier answer carries the shell, and the agent user has passwordless `sudo`, so that turn can already rewrite the hook itself. Stated limit, no new capability.
- **The drop of a note fails** (folder made read-only). Needs owner tier or `sudo` first; same reasoning.
- **A TLS certificate failure counts as no answer.** The backend URL is plain HTTP inside the agent network by default, and the effect is bounded like an outage.

## Coverage gaps
- No Docker pass (rule 8).
- Phase 3 scanners not run: no dependency change.
- Phases 4, 6 and 11: no workflow, integration or data-store change in the diff.
