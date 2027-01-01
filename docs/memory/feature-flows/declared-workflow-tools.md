# Feature: Declared-workflow MCP tools (trinity-enterprise#1550)

## What a workflow is

**A workflow** is an ordered run through named stations that a person declares once. Each
station is one agent running one playbook, with typed inputs and typed outputs; a station runs
after the stations it names, and may carry one equality condition on an upstream output. A saved
declaration is a version; it may run once the owner of every station's agent has approved their
station, and a run stays on the version it started on. The platform runs it: it admits each
step, records who did what, and stops and asks a person when a step fails. A workflow is not a
free-form builder and not a scripting language: there are no loops, no branches beyond the one
condition, no expressions and no code in a declaration, and it is not the coding harness's
`Workflow` tool. **A pipeline** is something else and keeps its name: an agent-owned pipeline is
long-running work an agent defines and advances by itself inside its own files
(`~/.trinity/pipelines/`); the platform only reads it (`list_agent_pipelines`,
`get_agent_pipeline_state`) and never runs or drives it. Rule of use: if the platform runs the
steps, say workflow; if the agent runs them, say pipeline; never use one word for the other.

## Overview

`src/mcp-server/src/tools/declared_workflows.ts` is a license-blind MCP proxy
over the declared, platform-run workflows an edition module may provide. The
open-source core runs no central engine (CLAUDE.md rule 8); in an OSS build the
backend has no such routes, and the list tool answers that the build does not
carry them. These tools never touch an agent's own pipelines — those stay
agent-owned and are read by `list_agent_pipelines` / `get_agent_pipeline_state`
(`tools/pipelines.ts`, #919), whose descriptions now say which is which.

## User Story

As a person, I declare a piece of work as steps across agents, the owner of each
agent approves their step, and I start and watch runs from my MCP client. As an
agent running a step, I record my step's output from inside that step's turn.

## Entry Points

- Registered in `src/mcp-server/src/server.ts` via `createDeclaredWorkflowTools(client, requireApiKey)`.
- 25 tools (the set `tool-visibility.test.ts` pins, each with its own `canAccess`):

| Tool | Kind | Who may call |
|---|---|---|
| `list_declared_workflows`, `get_declared_workflow`, `list_workflow_runs`, `get_workflow_run`, `list_workflow_waiting`, `get_workflow_measures` | read | a person's user key, or an agent's own key (narrowed by the backend to workflows the agent is a step of, or one a person named it as able to start; unknown and not-yours answer one not-found) |
| `get_workflow_catalog`, `get_workflow_form`, `check_workflow` | person's read (writes nothing) | a person's user key only |
| `declare_workflow`, `save_workflow_version` | person's act | a person's user key only |
| `approve_workflow_station`, `reject_workflow_station`, `withdraw_workflow_station` | person's act | a person's user key only (the backend requires the owner of that step's agent, or an admin) |
| `start_workflow_run` | person's act, or a named agent's | a person's user key (the workflow's owner, stop owner or an admin), or an agent's own key when a person who saved the version that runs now named that agent as one that may start it, in its owner's own turn (the backend refuses `agent_not_a_starter`, `agent_turn_not_owner`, `chain_too_deep`) |
| `pause_workflow`, `resume_workflow`, `cancel_workflow_run`, `retry_workflow_step` | person's act | a person's user key only |
| `archive_workflow`, `restore_workflow` | person's act | a person's user key only (the backend requires the workflow's owner, stop owner or an admin) |
| `approve_workflow_step`, `reject_workflow_step` | person's act | a person's user key only (the backend requires a person seated now in the step's role, or an admin once the ask sits with the admin seat) |
| `set_workflow_limits` | person's act | a person's user key only (the backend requires the workflow's owner or an admin) |
| `record_workflow_step_output` | step's agent | the step's own agent key only |

## The door (by key scope)

The door is picked from an allow-list over the session's key scope (#848,
#2323), the same shape as the project tools (trinity-enterprise#1322):

1. **Visibility** — `canAccess` per tool: reads and `start_workflow_run` use
   the project-tool access policy (user and agent scopes); person acts and the
   person's reads use the human-only policy (user scope); record-output uses
   the agent-key policy. System, ops, connector, delegate and any future scope
   see none of them (`tool-visibility.test.ts`).
2. **Refusal in the tool** — a key that calls anyway is refused before any
   request is sent: an agent key on a person's act → `persons_act`; a user key
   on record-output → `agent_key_only`; any other scope → refused by name. An
   agent key on `start_workflow_run` is not refused in the tool: whether a
   person named that agent is the backend's decision (step 3).
3. **The backend** decides the rest and its refusal codes pass through by name
   (`ApiError.body`, never a regex over the message).

## Notable behaviour

- `start_workflow_run` takes an optional `idempotency_key`, sent as the
  `Idempotency-Key` header; the same key answers with the run it already made
  (`replayed: true`). No key is derived when none is given. Called with an
  agent's key, it also sends that request's execution id
  (`X-Trinity-Execution-Id`), so the backend judges the start on the turn the
  agent is acting in; the run records the agent as its starter and the person
  who saved that version as answerable (trinity-enterprise#1655).
- `record_workflow_step_output` sends the platform-supplied execution id of
  THIS request (`X-Trinity-Execution-Id`, #2392) as the turn id; it is never a
  tool parameter, so a model cannot claim another turn. The backend refuses a
  turn that is not the step's live execution (`turn_not_live`).
- Every description says who may call it, and that a call is never re-sent by
  the tool.
- `pause_workflow` takes an optional `live_steps`: `finish` (the default; a
  step already running finishes) or `end_now` (it is ended and re-run as a new
  attempt on resume). Any other value is refused by the schema, and by the
  backend as `pause_mode_invalid` (trinity-enterprise#1552).
- `retry_workflow_step` (trinity-enterprise#1552) retries the stopped step of
  a stopped run. It sends `acknowledge_may_have_acted` only when given, and an
  optional `idempotency_key` as the `Idempotency-Key` header. There is no
  override tool: overriding a stopped step is a person's act on an
  interactive session only.
- `cancel_workflow_run` takes an optional `stop_no` (trinity-enterprise#1552):
  the stop being cancelled from, as the run reads it. Given, it
  is sent as the body `{"stop_no": n}`, and once the run has left that stop the
  backend refuses the cancel by name (`stop_already_decided`, naming the act
  that won) and nothing is cancelled. A negative or non-integer value is refused
  by the schema. Not given, no body is sent and the request is unchanged.
- `approve_workflow_step` and `reject_workflow_step` (trinity-enterprise#1553)
  decide a run's waiting approval step. Both take an optional
  `idempotency_key` (the `Idempotency-Key` header); reject sends `reason` only
  when given. A reject ends the run; there is no way back. They stay a
  person's act whatever an agent key may do elsewhere: an approval is a
  person's word. Their descriptions name the admin-seat case (an admin answers
  once the ask was moved there), the reject reason's bound (`reason_invalid`)
  and `station_agent_changed` (the approver agent changed since it was
  approved; the run keeps waiting); a starter may reject but not approve a
  release of an irreversible station.
- `get_workflow_run` passes the run read through unchanged; its description
  says a stopped run carries `stop_item` (whether its Inbox item is pending,
  and while none could be raised the count of tries and the last try).
- `set_workflow_limits` (trinity-enterprise#1553) sends only the limits named
  (`open_runs`, `waiting_approvals`, `starts: {count, per}` with `per` one of
  `hour`, `day`), never the workflow id, in the body.
- `declare_workflow` and `save_workflow_version` (trinity-enterprise#1553 M5)
  take an approval station (`kind: "approval"`, `approver: {role, agent}`,
  `after`, `when`; no agent or playbook), a playbook station marked
  `irreversible`, and the top-level `limits` block, and send them unchanged.
  The tool schema only shapes the call: the backend validates the declaration,
  and its refusals come back by their own code (`invalid_station`, and for a
  save whose `limits` differ from the workflow's, `limits_change_by_save`;
  limits change through `set_workflow_limits`).
- `start_workflow_run` may answer a start that waits for room: the run's state
  is `queued`, with its `position` and the `limit` holding it. The tool passes
  the backend's answer through unchanged.
- `list_workflow_waiting` (trinity-enterprise#1553) reads what waits on a
  person, for one workflow (`workflow_id`) or every workflow the key may see.
  It names no approver; an agent key's view carries no email. Like every tool
  an agent key is shown, its description ends by saying a declared workflow is
  not the coding harness's `Workflow` tool.
- `get_workflow_measures` (trinity-enterprise#1554) reads one workflow's
  measures over `days` (1 to 365, default 30), optionally for one `version`:
  run times (typical and slowest 1 in 10), counts by outcome, per-step time,
  retries, person wait and AI cost (null when not recorded).
- `get_workflow_catalog`, `get_workflow_form` and `check_workflow`
  (trinity-enterprise#1655) are the reads behind the create-and-change form.
  They write nothing and are a person's own: what a workflow can be built from,
  the latest version as the form edits it (with `editable` and why not), and a
  dry check of a declaration whose own refusals come back in the answer.
- `archive_workflow` and `restore_workflow` (trinity-enterprise#1655) archive
  and restore; nothing is ever deleted. Archive is refused while a run is
  running or waiting to start (`archive_run_open`); a restored workflow comes
  back paused. Repeating either answers the same state.
- The person-only tools are in the human-only census of the access module
  (the ent#719 count rose by eight of the original nine acts, `start_workflow_run`
  having moved to an in-tool row when a named agent may start a run; then by
  one for `retry_workflow_step`, three for `approve_workflow_step`,
  `reject_workflow_step` and `set_workflow_limits`, three for the form reads,
  and two for `archive_workflow` and `restore_workflow`: seventeen).

## Side Effects

- The tools hold no state: every call is one backend request, never re-sent by
  the tool. Writes happen behind the backend routes an edition module provides.
- Person acts change a workflow or run (a version saved, a station decided, a
  run started, paused, resumed, cancelled, retried, archived or restored, a
  step approved or rejected, limits set); each act and each refusal is
  recorded with who acted in the run record.
- `start_workflow_run` creates a run (or a `queued` start) once per
  `idempotency_key`; each station then executes as an ordinary agent turn
  through the existing execution path.
- `record_workflow_step_output` writes the output of the step whose live turn
  sent it.
- The reads (`list_*`, `get_*`, `check_workflow`) write nothing and raise no
  ask.

## Security Considerations

- The door is an allow-list over key scope (#848, #2323): an unknown or future
  scope sees and may call none of these tools.
- Person acts are refused for an agent key in the tool before any request
  (`persons_act`) and are in the human-only census, so a new person act cannot
  be added without a census row. The one act an agent may take,
  `start_workflow_run`, is decided by the backend on a person's naming, in the
  agent owner's own turn and bounded chain depth.
- Turn identity is never a tool parameter: the execution id on
  record-output and on an agent's start comes from the platform-supplied
  request header, so a model cannot claim another turn.
- Unknown and not-yours answer one not-found, so the reads are not an
  existence oracle. Agent-key reads carry no person's email.
- Backend refusal codes pass through by name (`ApiError.body`); the tool never
  rewrites them from message text.

## Related Flows

- [mcp-orchestration.md](mcp-orchestration.md) — the MCP proxy pattern and key scopes these tools follow.
- [agent-mcp-key.md](agent-mcp-key.md) — the agent key whose scope the door reads.
- [idempotency-keys.md](idempotency-keys.md) — the `Idempotency-Key` contract behind start, retry and step decisions.
- [script-playbooks.md](script-playbooks.md) — a playbook a station may run that executes a script with no model.

## Seams behind it

The backend side is an edition module registering into generic provider slots;
see `docs/memory/architecture/execution.md` → Run-step seams.

## Testing

- `src/mcp-server/src/tools/declared_workflows.test.ts` — the door by scope for
  every tool, the by-name refusals before any request, the idempotency header,
  the turn header on record-output, refusal codes passed through, an approval station and a `limits`
  block through the tools' own schema parse.
- `src/mcp-server/src/tool-visibility.test.ts`, `src/mcp-server/src/pipelines.test.ts`
  — visibility rows and the agent-owned tools' clarifying line.
- Run: `cd src/mcp-server && npm test`.
