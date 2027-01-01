# Feature: Script Playbooks — a playbook that runs a script, with no model (#1512)

## Overview

A playbook whose SKILL.md frontmatter declares `script: <file>` runs that file in the agent container when it is called as `/name [args]`, by any caller. No model process starts, no subscription or API key is used, and the result is what the script printed. Everything a hook would hold inside a model turn is asked by the backend before the run, and each check fails closed.

Requirement: `requirements/skills.md` §21.8 (pointer in `requirements/scheduling.md` §10.18). Architecture: `architecture/execution.md` → Script Playbooks.

## User Story

As an agent owner, I want a nightly health check or a data export that always runs the same way to run as a script, from a schedule, another agent or a chat, with the same approval and access rules as any playbook, and with a record of exactly what ran.

## Entry Points

- **Every `execute_task` producer**: the scheduler's cron tick and run-now (`routers/internal.py` → `execute_task(triggered_by="schedule" | "manual")`), an agent's or MCP's `/task` (`chat_execution_service.dispatch_parallel_task`), fan-out (`fan_out_service`), loops and event subscriptions. Branch: `TaskExecutionService.execute_task` step 1c (`services/task_execution_service.py`), after the skill-gate backstop and before `_admission_gate`.
- **`/chat`** (UI chat, MCP sequential `chat_with_agent`, connector `run_playbook`): `chat_execution_service.run_chat_turn` → `_script_chat_turn`, on push (inside the seam's `finally`) and on a pull pilot (before the turn is queued).
- **Terminate**: `POST /api/agents/{name}/executions/{id}/terminate` → `chat_execution_service.terminate_execution` → `_terminate_script_run` → `script_playbook_service.terminate`.
- **List**: `GET /api/agents/{name}/playbooks` (the agent page), `GET /api/agents/{name}/connector/playbooks` and `POST /api/internal/mcp-auth/playbooks` (MCP `list_playbooks`).

## Backend Layer (`services/script_playbook_service.py`)

1. **`dispatch(agent, message, execution_id, start_activity, **run_kwargs)`** — `parse_call` (regex `^/([A-Za-z0-9][A-Za-z0-9_-]{0,63})(\s|$)`); no match ⇒ `None`, no exec.
2. **`resolve`** — a stopped or missing container is not asked (`None`, today's answer for that door). One exec reads `~/.claude/skills/<name>/SKILL.md`; no file or no `script:` ⇒ `None`. The declaration is validated, its real path must stay in the folder and the file must be executable, and its sha256 is recorded on the call; a playbook folder that is itself a symlink ⇒ `script_outside_playbook`; args are split by `shlex` (≤ 64, ≤ 8 KB). A read that fails twice on a running container ⇒ `script_resolve_failed`.
3. **Refusal** ⇒ `fail_refused`: FAILED terminal through the one-terminal claim and `apply_result` (`error_code` `turn_refused`, or `capacity`), and a `script_run_refused` audit row.
4. **`execute`** = `check_controls` then `run`:
   - `check_gate` — the peer grant (`peer_skill_policy.check_load`) and `skill_gate_service.check_invocation` for the resolved names; anything but `allowed: true` refuses.
   - `check_shell` — `turn_tier_service.turn_tier_answer(...).shell is True`.
   - `check_tool_access` — read-only off, profile `full`, no deny lists.
5. **`run`** — slot (unless `slot_held`), start record on `script_run`, `mark_execution_dispatched`, strict `script_run_started`, then the exec on the module's own runner pool (a permit per thread: `script_runner_pool_size` Settings row → `SCRIPT_RUNNER_POOL_SIZE` env → 8, clamped 1–64, read when the pool is built; one agent holds at most 2 permits; none free ⇒ `script_capacity`, naming the bound): a constant `sh -c` guard re-reads the file's sha256 in the same exec and, only when it equals the one recorded at resolve, `exec`s `timeout -k 5 <cap> <script> <args…>` (a mismatch ⇒ `script_changed` through `fail_refused`, nothing run; `commit`/`dirty` on the record are taken over the whole playbook folder) as `developer` in `/home/developer` with `TRINITY_EXECUTION_ID`, `TRINITY_PLAYBOOK`, `TRINITY_TRIGGERED_BY`, `TRINITY_ARGS_JSON` (and `TRINITY_SCHEDULE_NAME`). Output read capped (256 KB / 32 KB, cut marked), redacted. The in-flight entry is set to `calling` for the whole exec.
6. **`_settle`** — `db.set_execution_script_run(eid, record + terminal, claim_terminal=True)`; the winner writes the terminal through `TaskExecutionService.apply_result(release_slot=False)` and `script_run_finished`; a loser returns the row as it stands and writes nothing. The slot is released once in `run`'s `finally`.
7. **`terminate`** — `cancel` signals every process whose environment carries the execution id, then settles CANCELLED through `_settle`.

## Data Layer

`schedule_executions.script_run` — nullable JSON TEXT (SQLite migration `execution_script_run`, Alembic `0130_execution_script_run`). NULL is a model run. Written by `set_execution_script_run` (start record; full record with `terminal` as the claim), read by `get_execution_script_run`. The scheduler skips `max_retries` for a row with `script_run` set.

## Agent Server

`agent_server/routers/skills.py`: `SkillInfo.script` is the frontmatter value (display only). Needs a base-image rebuild to appear; runs work on older images (the backend resolver reads SKILL.md itself).

## Frontend Layer

`utils/skillCards.js::scriptOf` + one `script` badge (`info`, `data-testid="skill-script-<name>"`) on own and library-assigned cards, drawn by `components/skills/SkillCard.vue`.

## MCP Layer

`tools/connector.ts` `list_playbooks` returns the backend's entries unchanged; `script: true` marks a script playbook (the file name is not sent).

## Trust Model

- The script runs with the agent's own environment and credentials, as a Bash call in a model turn would.
- Its result is what it printed: agent-attested, not checked by the platform.
- Who may start it is decided by the same gate, grant and tier as a model playbook, asked by the backend because no hook runs.
- Read-only agents and agents with a tool-access profile are refused: the script could not be held to them.

## Side Effects

- `schedule_executions.script_run`: the start record, then the full record with `terminal` (the one-terminal claim).
- The execution row's terminal status through `TaskExecutionService.apply_result` (the winner only), which closes the dispatch activity the seam opened.
- Platform audit rows: `script_run_started` (strict: no row, no run — `script_audit_unavailable`), `script_run_finished`, `script_run_refused`.
- A slot is held for the run and released once; a runner-pool permit is held until the worker thread ends.
- Inside the agent container: whatever the script itself does, with the agent's environment and credentials (see Trust Model). Nothing is re-run: no retry, and a backend restart mid-run fails the row.

## Security Considerations

- Fail-closed controls before any exec: skill gate and peer grant, shell tier, read-only and tool-access profile; an unreadable SKILL.md on a running container refuses (`script_resolve_failed`).
- The file must resolve inside its playbook folder and be executable; a symlinked playbook folder refuses (`script_outside_playbook`). Its sha256 is recorded at resolve and re-checked in the same exec that runs it, so a file swapped in between is not run (`script_changed`).
- Caller text reaches the container only as positional argv after the declared file, behind a constant `timeout -k` prefix; never through a shell.
- Output is capped and redacted against the agent's own `.env` values before it is stored or returned; that env read is bounded in bytes and values.
- Capacity is bounded per agent (2) and across the fleet (the pool size), so one agent cannot hold every runner.

## Error Handling

| Case | Answer |
|---|---|
| Not a script call | old path, unchanged |
| Refusal (any named reason) | FAILED, `script_run_refused`; `/task` and `/chat` answer 403 (`turn_refused`), capacity 429 |
| Exit ≠ 0 | FAILED, output in `error` |
| Cap reached | FAILED, `timed_out: true` |
| Terminate | CANCELLED (one terminal; a late exit writes nothing) |
| Backend restart mid-run | recovery fails the row; never re-run |

## Testing

`tests/unit/test_1512_script_run_column.py`, `test_1512_script_resolver.py`, `test_1512_script_controls.py`, `test_1512_script_runner.py`, `test_1512_script_audit.py`, `test_1512_script_seams.py` (every caller, `/chat` push and pull, terminate, one terminal over the real schema), `test_1512_script_list_mark.py`; `src/frontend/tests/unit/skillScriptBadge.mount.spec.js`; `src/mcp-server/src/connector.test.ts`.

## Related Flows

- [skill-gate.md](skill-gate.md) — the invocation gate asked before a script runs.
- [execution-termination.md](execution-termination.md) — the terminate path a script run joins.
- [skills-tab.md](skills-tab.md) — the skill cards that carry the `script` badge.
- [audit-trail.md](audit-trail.md) — where the start, finish and refusal rows land.
- [declared-workflow-tools.md](declared-workflow-tools.md) — a workflow station may run a script playbook.

## Deferred

Long scripts beyond the 120 s cap (backups, data pulls); streaming output; per-script resource limits; a declared named-arguments schema.
