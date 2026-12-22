# Scheduling

Cron-based automation for agents using APScheduler. Schedule recurring tasks with timezone support, execution history, and manual triggers.

For a single, agent-initiated, one-shot deferred follow-up rather than a recurring cadence, use [Agent Self-Reminders](agent-reminders.md) — the durable, one-shot sibling of a cron schedule.

> 📺 **Watch:** [Trinity Platform Demo](https://youtu.be/ivljtZqsxeo) *(May 2026)* · [all videos](../videos.md)

## Concepts

- **Schedule** -- A cron expression paired with a message or task sent to an agent at the specified times.
- **Execution** -- Each time a schedule fires, it creates an execution record with status, duration, response, cost, and model used.
- **Autonomy Mode** -- Master gate for an agent's schedules: nothing fires while autonomy is off. It is a gate, not a bulk edit -- it never changes each schedule's own on/off switch, so turning autonomy off and back on restores exactly the schedules you had enabled.
- **Scheduler Service** -- Standalone service with Redis distributed locks. Uses async fire-and-forget dispatch with DB polling for status.
- **Misfire Handling** -- If the scheduler restarts, missed jobs within a 1-hour grace window are caught up and fired immediately (`misfire_grace_time=3600`, `coalesce=True`, `max_instances=1`).

### Timezones

Schedules take any IANA zone name — including legacy aliases like `US/Eastern`, `Asia/Calcutta`, and `Europe/Kiev`. A timezone the platform cannot actually resolve is rejected when you create the schedule, with a message naming the problem, rather than being accepted and then silently never firing.

At a daylight-saving fall-back, a schedule's next fire time never moves backwards. A minute-stepped schedule such as `*/30 * * * *` in a zone leaving summer time keeps firing on its cadence through the repeated hour.

### Schedules from a template

A template can ship the recurring work its agent is designed to do in a `schedules:` block, and Trinity creates those schedules when the agent is created — through the UI, the API, and MCP alike. They appear here like any other schedule and are yours to edit, disable, or delete. See [Creating Agents](../agents/creating-agents.md).

**Keep the message to a bare playbook call.** The recommended shape for any schedule message — declared or hand-created — is a single line that invokes one of the agent's skills by name, e.g. `/daily-briefing`, with no inline instructions. The logic then lives in the versioned playbook, so changing what a scheduled run does is an edit to the skill, never to the schedule. A skill that normally asks questions at its decision points needs a headless mode (the abilities convention is a `--autonomous` argument) before it goes on a cron; otherwise every run blocks on a prompt nobody sees and burns its whole timeout. See [Abilities Marketplace](abilities-marketplace.md#playbook-calls--the-unit-of-inter-agent-work).

## How It Works

![Agent Schedules tab showing three active weekly schedules with cron expressions and execution history](../../screenshots/agent-schedules.png)

1. Open the agent detail page and go to the scheduling section.
2. Click **Create Schedule**.
3. Configure: name, cron expression (e.g., `0 9 * * 1-5` for weekdays at 9 AM), message/task, timezone, and description. The presets **Daily 9 AM**, **Weekly Mon**, **Every 6h** and **Every 30m** fill the cron field for the common cadences.
   A message of the form `/playbook [args]` naming a playbook that declares `script:` runs that script with no model, capped at 120 seconds and never retried — see [Script playbooks](skills-and-playbooks.md#script-playbooks-run-a-script-with-no-model).
4. Optionally select a model override from the **Model** picker — Claude Opus 5.5, Fable 5.2, Sonnet 5.5, Haiku 5.5 and older models are listed, or type any model id. Left empty, the schedule uses the agent's own model (the one set under **Settings › General › Model**, or declared by its template), else the platform default model (see [Model Selection](../agents/agent-configuration.md#model-selection)). Fable 5.2 is the most capable model, for the longest and hardest tasks; Sonnet 5.5 is fast with a 1M-token context window.
5. Enable or disable individual schedules with the toggle.
6. View execution history with status, duration, and cost.
7. Click **Run now** to trigger a schedule immediately.
8. Use the autonomy toggle to pause or resume all of the agent's scheduled work at once. Individual schedules keep their own enabled/disabled state across the toggle -- while autonomy is off, an enabled schedule shows a "Will not fire -- autonomy off" warning instead of being switched off.

### Cron expressions are checked as you type

The form validates the cron expression with the same grammar the scheduler uses, so a mistake is caught before you save rather than as a server error:

- While creating, an inline error appears under the field once you leave it with an invalid expression; while editing, an invalid stored expression is flagged immediately. **Create** (or **Update**) is disabled only while the field is non-empty **and** invalid.
- A schedule already stored with an expression the scheduler cannot register shows a warning triangle inside its cron chip in the list, with the tooltip **Invalid cron expression**. Such a schedule never fires until you fix it.

The server remains the authority: an expression the form accepts but the scheduler rejects still fails on save with the reason.

### Execution Flow

1. Scheduler fires and sends a POST to `/api/internal/execute-task` with `async_mode=True`.
2. Backend spawns a background task and returns immediately.
3. Scheduler polls the database every 10 seconds until execution completes.
4. Execution record is updated with response, cost, and duration.

On an agent piloting pull dispatch, the backend may hand the run to the durable queue instead of running it directly. The scheduler then polls that row to its real outcome, so retries and post-run validation still apply to a queued scheduled run.

### Run now and chain depth

**Run now** from the UI starts a fresh run. When an agent triggers a schedule with its own key (for example through `trigger_agent_schedule`), the run counts as one more hop in that agent's call chain, the same as a `chat_with_agent` call. A trigger past the chain-depth limit (8 hops by default) is refused with `403 inter_agent_depth_exceeded` before anything runs (`trigger_agent_schedule` returns it as a `retryable: false` result), and a retry of the run keeps its depth. Cron fires and webhook fires always start a new chain. See [Agent Network](../collaboration/agent-network.md#concepts).

## For Agents

### MCP Tools

| Tool | Description |
|------|-------------|
| `list_agent_schedules(name)` | List schedules |
| `create_agent_schedule(name, ...)` | Create schedule |
| `get_agent_schedule(name, id)` | Get schedule details |
| `update_agent_schedule(name, id, ...)` | Update schedule |
| `delete_agent_schedule(name, id)` | Delete schedule |
| `toggle_agent_schedule(name, id)` | Enable or disable |
| `trigger_agent_schedule(name, id)` | Manual trigger |
| `get_schedule_executions(name, id)` | Execution history |
| `get_agent_autonomy(name)` | Whether the agent's autonomy is on (the switch every schedule depends on) |
| `set_agent_autonomy(name, enabled)` | Switch autonomy on or off — for a person's key only, the agent's owner or an admin |

Beyond the name, cron expression, message, timezone and description, `create_agent_schedule` and `update_agent_schedule` accept the same optional settings as the API: `timeout_seconds`, `allowed_tools`, `model`, `max_retries`, `retry_delay_seconds`, `validation_enabled`, `validation_prompt`, `validation_timeout_seconds` (see [Post-Run Validation](#post-run-validation)), and `deliver_to_workspace_email`. On an update, a setting you leave out keeps its current value.

### API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/agents/{name}/schedules` | GET | List schedules |
| `/api/agents/{name}/schedules` | POST | Create schedule |
| `/api/agents/{name}/schedules/{id}` | GET/PUT/DELETE | CRUD operations |
| `/api/agents/{name}/schedules/{id}/enable` | POST | Enable schedule (owner/admin) |
| `/api/agents/{name}/schedules/{id}/disable` | POST | Disable schedule (owner/admin) |
| `/api/agents/{name}/schedules/{id}/trigger` | POST | Manual trigger (owner/admin). Optional body `{expected_updated_at}`; the answer's `run_access` says whose access the run has (see [Running a schedule someone else created](#running-a-schedule-someone-else-created)) |
| `/api/agents/{name}/schedules/{id}/take-over` | POST | Take over someone else's schedule (owner/admin, a person only; see below) |
| `/api/agents/{name}/schedules/{id}/executions` | GET | Execution history |
| `/api/agents/{name}/schedules/{id}/analytics` | GET | Per-schedule analytics (see below) |
| `/api/agents/{name}/schedules/analytics-summary` | GET | Per-schedule performance rollup for the whole agent (`?window=7d\|14d\|30d`) |

### Will this schedule fire?

Every schedule answer, over the API and over MCP, says whether the schedule will fire:

| Field | Meaning |
|-------|---------|
| `will_fire` | `true`, `false`, or `null` when it could not be worked out. It is never `true` for a schedule held by one of the reasons below |
| `held_by` | What holds it, or `null` |
| `will_fire_reason` | A plain sentence with the next step, when `will_fire` is not `true` |
| `next_run_at` | `null` whenever `will_fire` is not `true`, so a held schedule never shows a next run it will not make |

`held_by` is one of these, checked in this order:

| `held_by` | What happens at each cron fire |
|-----------|--------------------------------|
| `schedule_disabled` | The schedule's own switch is off. Nothing runs |
| `autonomy_off` | The agent's autonomy is off. Nothing runs and no row is recorded |
| `sync_frozen` | **Pause schedules while sync is failing** is on and git sync is failing. Each fire is recorded as `skipped` |
| `workspace_unreachable` | The schedule delivers to a Workspace address that can no longer reach the agent. Each fire is recorded as `failed` |
| `agent_stopped` | The agent is stopped. Each fire is recorded as `skipped`, with the reason *Agent is not running: '<name>' is stopped; start it with start_agent, then send the work again.* |

What is decided at each fire is not predicted: the agent's own [pre-check](#pre-check-hook), free capacity, the companion hold described below, and whether the run itself fails. A schedule with `will_fire: true` can still record a skipped or failed run.

**A stopped agent does not run its schedules.** A cron fire for a stopped agent is skipped, not failed, and **Run now** (or `trigger_agent_schedule`) answers `503` with the sentence above. Start the agent first. An agent that is in the middle of starting is not held.

**One name per agent.** Creating or renaming a schedule to a name the agent already uses is refused with `409` and the code `schedule_name_taken`. Names are compared without regard to case or surrounding spaces. Schedules that already share a name are left as they are.

**Triggering a schedule that is already running** answers `409` with the running execution's id in the body (`execution_id`) and in the `X-Execution-Id` header; `trigger_agent_schedule` returns `status: "already_running"` with that `execution_id`, so the caller can wait for the run that is in flight.

Manually triggering a schedule is an **owner or admin** action — someone the agent is merely shared with can read its schedules and their history but cannot start them. The `toggle_agent_schedule` and `trigger_agent_schedule` MCP tools are owner or admin actions too.

The agent's owner or an admin can disable, enable or delete any schedule on the agent without taking it over. If someone else created it, that person is told when it is disabled or deleted, unless they no longer have access to the agent: then nobody is told. Disabling it also turns its webhook off; the URL is kept, and enabling the schedule turns it back on. If its creator already switched the schedule off and kept the webhook on, open the schedule's webhook section and choose **Turn off**. A person the agent is shared with can change only the schedules they created, and only while they have access to the agent.

**A schedule whose creator no longer has access does not run.** When the person who created a schedule is removed from the agent's sharing, suspended, or their account is gone, every run of the schedule is refused before it starts, whichever way it comes (its timer, **Run now**, its webhook, a retry): the run shows as failed with `schedule_creator_lost_access`. The schedule shows **Does not run** and **Run now** is off (the API answers `409` with that code). The schedule itself is left as it is, and the agent's owner gets one alert in the Operating Room. Take it over to run it with your access, or delete it. Schedules the agent's owner created keep running, and so do an admin's while their account is active; a suspended admin's schedules stop like anyone's.

**A seated person's schedule** (on an instance where people are seated on agents) runs with that person's seat access and reads `runs_as: seat`; the panel says whose seat. If the seat ends, or the owner turns seated people's reach off, its runs get a shared person's access.

### Taking over a schedule someone else created

A schedule runs with the access of the person who **created** it. When someone the agent is shared with creates a schedule, its runs have their access, not the owner's: no shell commands and no tools the owner added. Each schedule read says so (`runs_as: shared_person`, with the reason in `runs_as_reason`).

To give such a schedule the owner's access, the agent's owner or an admin **takes it over**: they become its creator, and its runs have their access from then on.

- **Review first.** A take-over gives the owner's access to a prompt someone else wrote, so read the whole schedule first: the message, the allowed tools, the model and the validation prompt. The request repeats what you read: `expected_updated_at` (the schedule's `updated_at`) and `reviewed` (`message`, `allowed_tools`, `model`, `validation_enabled`, `validation_prompt`), copied unchanged from the schedule you read. If anything changed since then, the take-over is refused (`409 schedule_changed_since_review`): read it again and retry.
- **A person only.** An agent key, the system key or a connector key cannot take a schedule over, and there is no MCP tool for it. Your own `user` API key works, like signing in.
- **Not while it runs.** While a run of the schedule is queued, running or waiting to retry, the take-over is refused (`409 schedule_run_in_progress`).
- **Only when there is something to take over.** A schedule whose runs already have the owner's access is refused (`409 schedule_not_restricted`). A schedule that does not run because its creator lost access can be taken over. The schedule read's `can_take_over` says whether you may take it over.
- **The webhook is revoked.** Its URL stops working, so the person who created the schedule cannot use it to start runs with your access. Generate a new one if you need it.
- **Delivery to another person's Workspace.** If the schedule delivers to someone else's Workspace, you decide: `"delivery": "clear"` stops that delivery, or `"delivery": "keep"` with `"keep_delivery_to"` repeating the address keeps it. Without either, the take-over is refused (`409 schedule_delivers_to_another_person`). After a take-over those runs would have your access, so they are not kept by accident.
- **What the creator loses.** The person who created it can no longer edit, delete or manage the webhook of the schedule, and no longer sees its runs that have no user in its history. An edit they started just before the take-over does not land after it.
- **An admin's take-over** lasts while they keep the admin role. If they lose it, the schedule's runs have a shared person's access again.

Example:

```bash
curl -X POST http://localhost:8000/api/agents/my-agent/schedules/SCHEDULE_ID/take-over \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"expected_updated_at": "2026-11-08T09:00:00.000000Z",
       "reviewed": {"message": "Summarise my week", "allowed_tools": null, "model": null,
                    "validation_enabled": false, "validation_prompt": null},
       "delivery": "clear"}'
```

### Running a schedule someone else created

**Run now** on a schedule whose runs have another person's access stays available to the owner and admins. Trinity shows you a review first: the full prompt, the allowed tools, the model, validation and Workspace delivery. **Run once with my access** starts that one run with your access.

- **Only the version you reviewed runs.** If the schedule changed after you opened the review, nothing runs. The review shows the current version, and the run button stays off until you click **I've reviewed this version**.
- **Retries have the schedule's own access**, not yours.
- **The run is not validated**, even when the schedule has [post-run validation](#post-run-validation) on.

Over the API, send the `updated_at` of the schedule you read as `expected_updated_at`, signed in or with your own `user` key:

```bash
curl -X POST http://localhost:8000/api/agents/my-agent/schedules/SCHEDULE_ID/trigger \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"expected_updated_at": "2026-11-08T09:00:00.000000Z"}'
```

If the schedule changed since, the answer is `409 schedule_changed_since_review` and nothing starts. Without `expected_updated_at`, and always with `trigger_agent_schedule`, the run starts with the schedule's own access. The answer's `run_access` says which one you got: `caller` or `schedule`.

The person who created the schedule sees a run with the schedule's own access in its history, but not who started it.

An agent key cannot run such a schedule: the REST route answers `409 schedule_runs_as_shared_person`, and `trigger_agent_schedule` returns `status: "refused"` with that code and the backend's message. An agent key is refused the same way for a schedule a person seated on the agent created (`409 schedule_runs_as_seated_person`). Only a run already in flight comes back as `status: "already_running"`; a refusal means nothing was started, so there is no run to wait for.

## Delivering a Run's Output to Someone's Workspace

By default a scheduled run ends in the executions list — an operator's view. If the
run exists for one particular person (a morning brief, a weekly summary), you can
name them and have the output arrive as a message in **their Workspace conversation
with that agent** instead of only in the log.

Set `deliver_to_workspace_email` on the schedule:

```bash
curl -X POST http://localhost:8000/api/agents/my-agent/schedules \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{
        "name": "morning-brief",
        "cron_expression": "0 7 * * 1-5",
        "message": "Write my morning brief.",
        "timezone": "Europe/Kyiv",
        "deliver_to_workspace_email": "person@example.com"
      }'
```

The same field is available on `create_agent_schedule` and `update_agent_schedule`;
passing `null` on an update stops delivering. Leave it unset and nothing changes. The
schedule form in the UI has no field for it.

**Where it lands.** In that person's **Main** chat with the agent — the one constant
conversation per person per agent, which is where the agent reaches you when no
particular chat is the right home for a message. It reads like any other message
from the agent, and it can be rated like one.

**Who you can name.** Someone the agent is already shared with, or its owner. If the
address cannot reach the agent — never shared, share revoked, blocked, or simply unknown —
**the run fails and says so** on the execution row rather than running and quietly
delivering nowhere. A malformed address is rejected when you save the schedule, not
hours later on the first fire.

**Who can set it.** You can always name yourself. Naming anyone else takes the agent's
owner or an admin — on create and on update alike — so that someone the agent is merely
shared with cannot put a recurring message of their choosing into a colleague's chat.
A person may always clear the address.

**What an agent can do.** With its own key, an agent can only address its owner. It can't
point a schedule at anyone else. On a schedule that already delivers to someone else, it
can't change, clear, enable, disable, trigger or delete it, or manage its webhook. It's
refused with `agent_cannot_address_another_person`, even with the schedule-management
permission. Who an agent speaks to unprompted is the owner's decision.

**When it shows up.** The message is saved as soon as the run finishes, but the
Workspace does not poll a conversation you already have open. So it appears the
next time that person loads the Workspace or switches to the chat — fine at daily
cadence, and worth knowing if you were expecting it to pop up mid-conversation. It
also avoids cutting into a turn already in progress in that chat: it waits up to two
minutes for that reply to finish, then writes regardless.

**Delivered once.** Each fire delivers at most one message, even if the platform
has to retry internally.

**Rateable.** The delivered message is an ordinary reply from the agent, so the
person can rate it like any other — see [Workspace](../sharing-and-access/workspace.md#reading-replies).

### The run remembers the person

A run of a schedule that names a person runs as that person's seat. Before it
starts, the agent receives that person's per-person memory — the same notes it
sees in a chat with them — and it can write them back with `write_user_memory`,
passing the run's `execution_id`. So a morning brief can carry open loops and
commitments forward to the next one. This holds for a cron fire, **Run now**, and
a webhook fire alike: the run serves the named person, not whoever pressed the
button. A scheduled run that names no one still cannot write anyone's memory.

`write_user_memory` replaces the whole notes blob, so the agent must write the
complete updated notes, not just the new part. Every write is recorded, and the
person can see what the agent changed and undo the latest write in their
Workspace. Another agent cannot write through this agent's run.

The platform refuses the write while another turn that serves someone else is
running on the same agent, because it cannot tell the two turns apart. So if one
agent briefs several people, give each schedule its own time: a brief cannot save
its notes while another brief runs, and the agent is told to say the note was not
saved.

### Held until a companion is marked ready

An agent whose template declares a role is a **companion**. While its owner has
not marked it ready, its cron-fired Workspace brief is **held**: the run is
recorded as a `skipped` execution with the reason (*"… is a calibrating companion —
its proactive brief runs once its owner marks it ready"*) and the next run time
advances. A held brief is never a failure, never retried and never alerted. The
owner flips the companion between **calibrating** and **ready** on its **Role**
card in the Workspace agent details; only the owner's mark counts, not what the
agent writes about itself.

- The hold applies only to cron fires of a schedule with a Workspace recipient.
  **Run now**, webhook fires and schedules without a recipient always fire.
- Agents that declare no role are never held.
- When the readiness cannot be read (the backend, Docker or the template is
  unreachable), the brief fires and the reason is logged.
- On upgrade, every agent whose brief was already firing was marked ready, so no
  existing brief stops. The role card shows that mark as *carried over*.
- `READINESS_CHECK_TIMEOUT` in `.env` bounds the scheduler's check.

## Per-Schedule Analytics

Each schedule has an analytics view summarizing how it has been performing over a selectable time window.

### At-a-Glance Scorecards

Performance shows up in two places without opening any analytics card:

- **Schedules tab** — each schedule row carries inline stats: 7-day success rate, average duration, and a last-run status dot.
- **Agent Overview tab** — a **"Schedules performance"** section rolls up every schedule for the selected window (success rate, average duration, run count, tool-call count per schedule) and deep-links to the Schedules tab. Tool counts are sampled over the newest runs.

Both are fed by one endpoint: `GET /api/agents/{name}/schedules/analytics-summary?window=7d|14d|30d` — one row per schedule, including zero-run schedules.

### Detailed Analytics Card

1. Open the agent's Schedules tab.
2. Click **Show execution history** on a schedule.
3. An **Analytics** card appears below the history with a window toggle (**24h / 7d / 30d**).

The card shows run counts, success rate (over [finished runs only](../operations/executions.md#what-the-success-rate-counts)), duration percentiles (p50 / p95 / p99), total cost, the top tools the schedule called, and a daily timeline of successes, failures, and cost.

### Via the API

```
GET /api/agents/{name}/schedules/{id}/analytics?window_hours=168
```

- `window_hours` must be one of `24`, `168` (7 days), or `720` (30 days). Default: `168`.
- Returns execution counts by status, success rate (`null` when no run in the window has finished), duration p50/p95/p99, cost totals, the top 5 tool calls, and a gap-filled daily timeline (UTC day buckets).
- Read-only — works even when the agent is stopped. Full response schema at [Backend API Docs](http://localhost:8000/docs).

On high-traffic schedules the duration percentiles are computed over the newest 5,000 successful runs; the response reports `sampled: true` when this cap applies. Counts and the timeline always cover the full window.

## Automatic Retry

Failed executions can automatically retry with configurable delay and attempt limits.

### Configuration

| Field | Default | Range | Description |
|-------|---------|-------|-------------|
| `max_retries` | 0 | 0-5 | Max retry attempts (0 = disabled) |
| `retry_delay_seconds` | 60 | 30-600 | Delay between retries |

Retries are off by default: a schedule created in the UI (**Max Retries** → **Disabled (default)**) or over the REST API has `max_retries: 0`. The `create_agent_schedule` MCP tool is the exception and defaults to 1 retry; pass `max_retries: 0` there to turn it off.

### Retry Behavior

1. Execution fails (error or timeout)
2. If `max_retries > 0` and attempts remain, scheduler waits `retry_delay_seconds`
3. Rate-limit errors (429) use 2x delay, capped at 300 seconds
4. Retry creates a new execution record linked to the original
5. Process repeats until success or max retries exhausted

A run that stopped at its turn limit (`max_turns`) is never retried: the same task under the same cap stops at the same place, so a retry would only spend another full turn budget.

A retry of a cron-fired run is held to the same gates as the fire itself. If the agent's autonomy was turned off in the meantime, the retry is dropped and no row is written; if a git-sync pause engaged, the retry is recorded as `skipped` with the reason. A retry of a run you started by hand or by webhook is not gated, just as that run was not. A retry always has the schedule's own access, even when the run it retries had yours (see [Running a schedule someone else created](#running-a-schedule-someone-else-created)). A retry also delivers its answer to a person's Workspace when the schedule is set to, so the person sees the retry's answer, not only the first attempt's failure.

### Execution Grouping

Retries are linked to their original execution:

| Field | Description |
|-------|-------------|
| `attempt_number` | Which attempt (1 = first try, 2 = first retry) |
| `retry_of_execution_id` | Links to original execution |

The execution list groups retries under their parent execution for clarity.

### Statuses

| Status | Meaning |
|--------|---------|
| `pending_retry` | Failed, retry scheduled but not yet fired |
| `running` | Retry in progress |
| `success` / `failed` | Final outcome |

## Post-Run Validation

A run can report success without having done the work. Post-run validation checks for that. When it is on, each run that finishes successfully is followed by **one more execution on the same agent**, in a clean context, that audits the run. By default it reads the original task and the response, checks the workspace for the claimed results, and returns a pass, fail, or partial verdict.

It is off by default, and the schedule form in the UI has no field for it. Set it over the API or with `create_agent_schedule` / `update_agent_schedule`:

| Field | Default | Range | Description |
|-------|---------|-------|-------------|
| `validation_enabled` | `false` | — | Run the validation pass after each successful run |
| `validation_prompt` | built-in auditor prompt | — | Your own auditor instructions. The run's task and response are attached automatically; to place them yourself, write a full template with `{original_message}` and `{execution_response}` |
| `validation_timeout_seconds` | 120 | 30-600 | Timeout for the validation execution. The API clamps a value outside the range; the MCP tools refuse it |

What to expect:

- **It costs a run.** The validation pass is a real execution. It goes through the agent's normal capacity and appears in the execution list with trigger `validation`.
- **The verdict is recorded on the original run.** Its `business_status` becomes `validated` on a pass, or `failed_validation` on a fail or partial. A successful run on a schedule with validation off is marked `skipped`.
- **A run with nothing to inspect is not judged.** If the run's response is empty, no validation pass runs and `business_status` becomes `validation_unavailable`. That raises no alert and never counts as a pass.
- **A run with your access is not judged.** When you run [a schedule someone else created](#running-a-schedule-someone-else-created) with your own access, no validation pass follows and `business_status` becomes `not_validated_caller_access`.
- **Long responses keep their ending.** The validator sees up to 16,000 characters of the response; beyond that it sees the beginning and the last 12,000 characters, so a closing status line is always included.
- **A failed verdict raises one high-priority alert**, titled **Validation Failed**, in the Operations queue. It carries the verdict summary and the individual checks.
- **It does not retry.** Retries only follow a technical failure, and validation only runs after a technical success.

## Pre-Check Hook

An optional executable shipped by an agent template that gates each cron tick before Claude is invoked. When present, it lets the agent decide at runtime whether the scheduled work is actually needed — so empty polls (no new PRs, no new emails, no alerts) consume zero tokens.

### How It Works

1. The template ships `~/.trinity/pre-check` as an executable file with a shebang (`#!/usr/bin/env python3`, `#!/bin/bash`, etc.).
2. Before each scheduled cron tick, Trinity runs the file inside the agent container, with the firing schedule's id, name and message in its environment (see [For Template Authors](#for-template-authors)).
3. The scheduler acts on the output:

| Pre-check result | Scheduler action |
|---|---|
| No `~/.trinity/pre-check` file | Fire as usual (backward-compatible) |
| Exit 0, non-empty stdout | Fire — stdout becomes the chat message (overrides the schedule's configured message) |
| Exit 0, empty stdout | Skip — record a `skipped` execution row, no Claude invocation, zero cost |
| Exit non-zero | Fail-open — log the error and fire with the original message |
| Timeout (>60s) or error | Fail-open — fire with the original message |

### Key Behaviors

- **Language-agnostic** — the hook is exec'd directly by Trinity; the interpreter is chosen by the file's shebang. Any language that produces a binary or has a system interpreter works.
- **Manual triggers bypass the hook entirely** — clicking **Run now** always fires, regardless of what the hook would return.
- **Skipped executions appear in the execution list** with status `skipped`, zero cost, and a reason string. They do not count against retry limits.
- **Fail-open** — a broken or slow hook never suppresses a scheduled invocation. The schedule fires as usual and the error is logged.

### For Template Authors

Place the hook at `~/.trinity/pre-check` (no extension), make it executable (`chmod +x`), and include a shebang. The hook receives no arguments. It should print the work description to stdout if there is work, or print nothing (empty stdout) if there is nothing to do.

The hook runs before **every** cron schedule on the agent, and what it prints replaces the message of the schedule that is firing. Trinity tells it which schedule that is through three environment variables:

| Variable | Value |
|---|---|
| `TRINITY_SCHEDULE_ID` | The firing schedule's id |
| `TRINITY_SCHEDULE_NAME` | The firing schedule's name, as shown on the **Schedules** tab |
| `TRINITY_SCHEDULE_MESSAGE` | The firing schedule's configured message, verbatim |

An agent with more than one schedule should branch on them: gate the schedule the hook is for, and print `TRINITY_SCHEDULE_MESSAGE` back for the others so they run their own task. A name can be edited on the **Schedules** tab; key on the id if the hook must survive a rename. Output is capped at 32,000 characters, so a longer message is cut when printed back. Versions of Trinity before these variables existed leave them unset — a hook that may run there should treat an unset `TRINITY_SCHEDULE_ID` as "schedule unknown" rather than as "some other schedule".

Example (Python):
```python
#!/usr/bin/env python3
import sys
# ... check for new items ...
if new_items:
    print(f"Review {len(new_items)} new PRs: {', '.join(new_items)}")
# else: exit 0 with empty stdout → Trinity records a skip
```

Example (bash) — an agent with an hourly refresh and a daily brief, where only the refresh is gated:
```bash
#!/bin/bash
# Every schedule except the hourly refresh runs its own message unchanged.
if [ -n "$TRINITY_SCHEDULE_ID" ] && [ "$TRINITY_SCHEDULE_NAME" != "Hourly refresh" ]; then
  printf '%s\n' "$TRINITY_SCHEDULE_MESSAGE"
  exit 0
fi
# ... check for new data ...
if [ -n "$new_data" ]; then
  echo "/update-dashboard"
fi
# else: empty stdout → Trinity records a skip for the hourly refresh only
```

## Per-Schedule Timeout

Each schedule has an optional `timeout_seconds`. When it is unset (`null`), the schedule inherits the agent's `execution_timeout_seconds` cap. When set, it cannot exceed that cap:

- Creating or updating a schedule with `timeout_seconds > agent.execution_timeout_seconds` returns `400 error=schedule_timeout_exceeds_agent_cap`.
- Lowering the agent cap below an active schedule's timeout returns `400 error=agent_timeout_below_active_schedules`.

Raise the agent cap first, then raise the schedule timeout.

## Limitations

- Execution timeout is per-agent configurable (default 60 minutes, max 2 hours).
- Parallel execution is controlled by per-agent capacity slots (default 3).
- Missed jobs are only caught up within the 1-hour grace window.
- Retries count against the agent's parallel capacity slots.
- Pre-check hooks run with the same permissions as the agent's normal tool calls (`developer` user inside the container).
- A template may declare at most 20 schedules. Beyond that the list is truncated, with the reason reported.
- A companion's brief stays held until its owner marks it ready. An agent that removes its own role declaration before its owner has marked it takes itself out of the hold.
- If the agent has **Pause schedules while sync is failing** enabled and its git sync has failed three times in a row, the scheduler skips firing until sync recovers.

## See Also

- [Managing Agents](../agents/managing-agents.md) — agent lifecycle, start/stop
- [Agent Configuration](../agents/agent-configuration.md) — autonomy mode, execution timeout
- [Agent Loops](agent-loops.md) — bounded sequential task repetition
- [Agent Self-Reminders](agent-reminders.md) — one-shot, durable, agent-initiated deferred follow-ups
- [Approvals](approvals.md) — human-in-the-loop gates for scheduled work, and where a failed validation alert lands
- [Workspace](../sharing-and-access/workspace.md) — where a delivered run lands
