# Chat API

API endpoints for agent chat, voice, streaming, and public chat access.

**Note:** All endpoints require JWT Bearer token unless noted. See [Authentication](authentication.md) for details. Full request/response schemas available at [Backend API Docs](http://localhost:8000/docs).

## Endpoints

### Authenticated Chat

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/agents/{name}/chat` | POST | Send message (stream-json output); accepts `files` attachments (see below) |
| `/api/agents/{name}/chat/sessions` | GET | List sessions. `?status=connector` lists the conversations held through connector keys you created, which no other list shows |
| `/api/agents/{name}/chat/sessions/{id}` | GET | Session with messages. Add `?status=connector` to open a connector key's conversations |
| `/api/agents/{name}/chat/sessions/{id}/close` | POST | Close session |
| `/api/agents/{name}/chat/history/persistent` | GET | Persistent history |
| `/api/agents/{name}/chat/history` | GET | The agent's current `/chat` conversation |
| `/api/agents/{name}/chat/history` | DELETE | Reset `/chat`: the agent's own conversation and every person's start fresh on their next turn (owner or admin) |
| `/api/agents/{name}/chat/session` | GET | Current `/chat` session info, including context usage |
| `/api/agents/{name}/model` | GET / PUT | Read or set the model the agent uses for subsequent messages. On a Claude Code agent, PUT also saves the value as the agent's own model, which turns the platform starts run on; if the save fails after the agent accepted it, the answer is `500` `model_not_saved`. GET adds `default_model`, `backend_turn_model`, `default_model_source` and `default_model_refused` (see [Model Selection](../agents/agent-configuration.md#model-selection)). An agent's own refusal (for example `400` for an invalid model, naming the valid ones) reaches you with its status and detail; an unreachable agent or an agent error answers `503` |
| `/api/agents/{name}/activity` | GET / DELETE | Session activity summary; clear it |
| `/api/agents/{name}/activity/{tool_id}` | GET | Full detail of one tool call |

`POST /chat` runs one turn at a time per agent. While the agent is busy, further requests queue (up to 3 waiting); beyond that the route answers **429** with `retry_after: 30`. A stopped agent answers **503** with `Agent is not running: '<name>' is stopped; start it with start_agent, then send the work again.` An agent that is being started or recreated answers **503** with `Agent is not running yet: '<name>' is being started; retry shortly.` and a `Retry-After: 10` header. `POST /task`, a manual schedule trigger, fan-out and a loop start refuse a stopped agent the same way; webhook triggers, reminders and event subscriptions are not gated like this.

#### Whose conversation a turn continues

`POST /chat` continues a conversation that belongs to who the turn is for. The platform decides it; a request cannot name a conversation.

- **The agent's own conversation**: only a turn that serves the agent's owner continues it. That is the owner's own turn, and a turn another agent starts for the owner.
- **Your own conversation**: when you are anyone else with an account (a person the agent is shared with, an admin who is not the owner, a person seated on the agent) and you call with your own session, your own MCP key or a sign-in from an app, your turns continue your own conversation with the agent. Nobody else's turns read it or continue it. This holds on Claude Code and Gemini CLI agents; on Codex and OpenCode agents your turn starts fresh each time.
- **A fresh conversation each time**: every other turn. A turn through a connector key, a turn another agent starts for someone other than the owner, and a turn that names nobody.

The `session` numbers in the answer (cost, context size, message count) are those of the turn itself unless the turn ran in the agent's own conversation.

On an agent that still runs an older base image, a turn that is not in the agent's own conversation starts fresh each time on Gemini CLI and Codex. When Trinity cannot keep such a turn apart from the agent's own conversation, it does not run it. The answer says why, and the `X-Trinity-Error-Code` header carries the code:

| Status | Code | What to do |
|--------|------|------------|
| 409 | `agent_image_outdated` | The agent's image is from a 0.9 release. Its owner updates the base image, then stops and starts the agent. |
| 502 | `isolation_check_failed` | Trinity could not check what the agent supports. Try again in a moment. |

The owner's own turns are not affected, with one exception: a skill that requires approval and that the owner approves for themselves runs outside the agent's own conversation, so it is checked too. On an agent with a 0.9 image it gets the 409 above.

`POST /task` with `resume_session_id` ("Continue as Chat") resumes a conversation only when every run of the agent that used it was yours; an admin signed in may resume any.

Limits to know: your conversation is not started fresh when your access to the agent is lowered (the owner's reset ends it); only the owner or an admin can reset; and a turn that may run commands on the agent can read the files every conversation is stored in.

#### Failed turns

A turn whose run ends in an error is a failed execution, recorded with the run's real error — even when the agent had already written part of an answer, and on a resumed turn as well as a fresh one. `POST /chat` then answers with an error status rather than a `200` whose reply text is the error message. If the agent actually finished the turn and only the final result event was lost, Trinity recovers the reply instead of failing it.

#### Pull-mode pilot agents

Pull mode is an experimental, operator-only setting: agents named in `PULL_MODE_PILOT_AGENTS` take their work from Trinity's durable queue instead of having it pushed to them (see [Agent Network](../collaboration/agent-network.md)). On those agents only:

- `POST /chat`, the Workspace, the session API, public links, Slack/Telegram/WhatsApp, rooms and paid chat all enqueue the turn and wait for a worker to claim it. A turn no worker claims within the agent's timeout fails as a capacity error (the session API answers `429`). A caller that disconnects while its turn is still queued cancels it.
- An async `/task` always answers `queued`, idle or not; its `message` says the task is queued for the agent's worker pool.
- `/chat` memory follows the rule above, and the conversation is kept in the database per person: a turn another agent starts for someone other than the owner starts fresh, and no longer continues the conversation of the calling agent's owner. A second turn on the same conversation waits up to 30 seconds, then gets `429`; other callers' turns run in parallel.
- `GET /chat/history` returns *your* conversation from the database. `DELETE /chat/history` makes every caller's next turn start fresh and closes the conversations `/chat` was using.

Agents not in the pilot are unchanged.

### Voice Chat

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/enterprise/client-portal/agents/{name}/voice/start` | POST | Start a Workspace voice call bound to a chat (`portal_session_id`); returns a single-use `websocket_ticket`; 409 while a reply is in flight |
| `/api/agents/{name}/voice/start` | POST | Start a per-agent voice session (retained for API clients; the UI starts calls in the Workspace). Signed-in sessions only; returns a single-use `websocket_ticket` |
| `/api/agents/{name}/voice/stop` | POST | Stop session |
| `/api/agents/{name}/voice/status` | GET | Session status |
| `/ws/voice/{session_id}` | WS | Audio WebSocket bridge (URL returned by `voice/start`). Send `{"type":"auth","ticket":...}` as the first frame and wait for `auth_ok`; no credential goes in the URL — see [Connecting the voice socket](../advanced/voice-chat.md#connecting-the-voice-socket) |

The per-agent voice prompt, voice name and canvas panel routes are listed in [Voice Chat](../advanced/voice-chat.md#api-endpoints).

### Public Chat (no auth)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/public/chat/{token}` | POST | Public chat |
| `/api/public/history/{token}` | GET | Public history. An anonymous visitor's `session_id` query parameter must be 1 to 128 characters of `A-Z a-z 0-9 _ -`; any other value names no session and the history is empty |
| `/api/public/executions/{token}/{execution_id}/status` | GET | Status of a turn started from this link. It answers only for turns this public link started; any other execution id is `404`. A link with email verification requires the `session_token` of the visitor who started the turn, as a query parameter (`401` without a valid one, `404` for another visitor's turn). |
| `/api/public/executions/{token}/{execution_id}/stream` | GET | Live activity for that turn (SSE). Same requirements as `status`. |
| `/api/public/executions/{token}/{execution_id}/terminate` | POST | Stop a turn started from this link. Scoped per link **and** per trigger: it stops only turns this public link started — never a scheduled run, an operator chat, or a Workspace turn on the same agent. A link with email verification requires the same `session_token` that started the turn. |
| `/api/public/canvas/{token}` | GET | Resolve a canvas share link (the page at `/canvas/s/{token}`). A `public` share renders with no credential; an `authorized` share answers **401** until the viewer signs in and is re-checked against the agent's access list. Unknown, revoked and expired tokens are told apart only where the holder already knew the canvas existed. See [Agent Canvas](../agents/agent-canvas.md#sharing-a-canvas-and-saving-it-as-a-pdf). |

### Paid Chat (x402)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/paid/{agent_name}/chat` | POST | Paid chat (402/200) |
| `/api/paid/{agent_name}/info` | GET | Payment requirements |

### Task Execution

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/agents/{name}/task` | POST | Submit a stateless task. `async_mode: true` returns at once with `status: "accepted"` and an `execution_id`; otherwise the call holds until the task finishes (see below). Accepts `files` attachments. |
| `/api/agents/{name}/executions` | GET | List executions |
| `/api/agents/{name}/executions/{id}` | GET | Execution details (status, response, cost) — the polling target for `async_mode` and for a receipt |
| `/api/agents/{name}/executions/{id}/log` | GET | Full execution transcript (tool calls and results) |
| `/api/agents/{name}/executions/{id}/stream` | GET | Live execution log (SSE) while it runs |
| `/api/agents/{name}/executions/running` | GET | Executions currently running on the agent |
| `/api/agents/{name}/executions/{id}/terminate` | POST | Stop a running or queued execution. Answers `terminated`, `cancelled_while_queued`, `cancelled_while_parked`, or `already_finished`; a stopped run ends as `cancelled`, not `failed`. |
| `/api/agents/{name}/fan-out` | POST | Dispatch N tasks in parallel — see [Fan-Out](../automation/fan-out.md) |
| `/api/agents/{name}/fan-out/{fan_out_id}` | GET | Poll a fan-out batch while it runs — see [Fan-Out](../automation/fan-out.md#polling-a-batch) |

#### Sync task calls and the `execution_id` receipt

A synchronous `/task` call (the default, `async_mode: false`) holds the HTTP connection for the whole run — at capacity it queues on the same connection and long-polls until the execution reaches a terminal state. The MCP `chat_with_agent(parallel=true)` tool wraps this route and gives up before the MCP gateway does, answering with `{status: "queued_timeout", execution_id}` so the caller reads the outcome with `get_execution_result` (over REST, `GET /api/agents/{name}/executions/{id}`) instead of re-sending — see [MCP Server](../integrations/mcp-server.md#key-tools-worth-knowing). If you know the task will run long, send `async_mode: true` from the start.

A sync `/task` that fails, times out, or is cancelled releases its `Idempotency-Key` claim, so a legitimate retry with the same key goes through instead of answering `409` for the rest of the day; a call whose long-poll timed out while the execution was still queued or running completes the claim with the same `queued_timeout` receipt, so a replay answers `200` with the execution to poll.

#### File attachments

`POST /chat` and `POST /task` accept a `files` array of `{name, mimetype, size, data_base64}` (raw base64 or a `data:` URI). Images are passed to the agent as vision content; other files land in `/home/developer/uploads/` inside the container. Accepted: images, plain text, CSV, JSON, and **ZIP** (stored unextracted — the agent unpacks it itself). Rejected: PDF, tar/gzip/rar, audio, video. Web limits: 3 files per message, 5 MB per file, 10 MB of images in total.

#### Model override

`POST /chat`, `POST /task`, and `POST /api/agents/{name}/sessions/{id}/message` (see [Agent Sessions](../agents/agent-session.md)) accept an optional `model`. The value is checked before anything is dispatched:

- Empty, whitespace, or omitted means the agent's own model, else the platform default; the model the run used is recorded as `model_used`.
- Otherwise it must start with a known model family, ignoring case: a short alias (`sonnet`, `opus`, `haiku`, `fable`) or a full id (`claude-…`, `gemini-…`, `gpt-…`, `codex…`). Suffixes such as `[1m]` are kept.
- Anything else is refused with **422**, and the error names the value: `'<value>' is not a model id. Use a short alias (sonnet, opus, haiku, fable) or a full id such as '…'.`

A refused request starts no execution. It does not use up its `Idempotency-Key`, and a refused session turn leaves no unanswered message in the session. The check is on the shape only: an id with a valid prefix that the provider does not serve still fails when the run starts.

#### Per-task `max_turns`

`POST /task` accepts an optional `max_turns` (1–500). It can only tighten the agent's `max_turns_task` guardrail, never raise it: the agent runs on the lower of the two, and a missing value leaves the guardrail in force. It applies to sync and async tasks, a queued task, and a task released by a skill approval. A task that stops at the cap fails with `422` and `X-Trinity-Error-Code: max_turns` (see [Agent Guardrails](../agents/agent-guardrails.md)). That failure is final for its `Idempotency-Key`: the same key replays the same `422` with `X-Idempotent-Replay: true` instead of running the task again. Claude Code agents only; Gemini and Codex log the value and rely on the timeout.

#### Declining the caller wake: `wake` and `caller_wait_ms`

These two optional body fields are read only when an agent's own key makes the call (`X-Source-Agent`), on `POST /task` and `POST /chat`. They decide whether the calling agent is woken when the run ends (see [Agent Network → Wake on Ending](../collaboration/agent-network.md)).

| Field | Type | Meaning |
|-------|------|---------|
| `wake` | boolean | `false` declines the wake for this run, sync or async. `true` or absent keep the default; a call cannot switch on a wake the owner switched off. An async receipt then carries `wake_on_ending: {"effective": false, "source": "call"}` |
| `caller_wait_ms` | integer, 1 to 86,400,000 | How long the caller waits for the reply to a sync call. A run that ends at least 10 seconds before that wait is over was answered inline and wakes nobody; one that ends later keeps its wake. Ignored on an async call |

A sync call that sends neither field is woken as before. The attribution of the call (the collaboration activity, the source agent on the execution) is the same either way.

#### Deprecated: per-task `timeout_seconds`

The `timeout_seconds` field on the task request body is **deprecated** and will be removed in a future release. The agent's execution timeout (`GET/PUT /api/agents/{name}/timeout`) is authoritative.

Current behavior: the field is still honored, but values above the agent's timeout cap are clamped down to the cap (the server logs a deprecation warning). Omit the field — the task then uses the agent's configured timeout. To run longer tasks, raise the agent's timeout cap instead.

## Idempotency

Endpoints that trigger an execution accept an optional `Idempotency-Key` header so you can retry safely without creating duplicate executions. Pick any unique string per logical request (e.g., a UUID) and resend it on retry:

```bash
curl -X POST http://localhost:8000/api/agents/my-agent/task \
  -H "Authorization: Bearer <token>" \
  -H "Idempotency-Key: 7f3a2c1e-..." \
  -H "Content-Type: application/json" \
  -d '{"message": "Summarize the latest reports"}'
```

- The same key within 24 hours returns the original result with the header `X-Idempotent-Replay: true` — no second execution is created. The one exception is a **receipt** whose run has ended without success (see the table below): then the same key starts a new run.
- A duplicate sent while the first request is still running returns **409** with the original `execution_id` to poll (for `/fan-out`, that field carries the batch's `fan_out_id`).
- If the first attempt was rejected before dispatch (e.g., at capacity), the key is released so the retry goes through.
- The header is optional and fail-open: omitting it preserves normal behavior, and a dedup-layer error never blocks a real request.

### Retrying after a failed run (`/chat` and `/task`)

An async `/task` answers with a receipt — `{"status": "accepted" | "queued" | "queued_timeout", "execution_id": ..., "async_mode": true}`. A sync `/task`, or a `/chat` turn on a pull-mode agent, that outlives its wait answers `504` but stores the same kind of receipt (`queued_timeout`). That stored receipt is what an identical request replays, as a `200` with `X-Idempotent-Replay: true`. Whether it is replayed depends on how its run is doing:

| The receipt's run is… | An identical request with the same key gets |
|---|---|
| `queued`, `running` or `pending_retry` | the original receipt (`X-Idempotent-Replay: true`) |
| `success` | the original receipt — read the result from the execution |
| `failed`, `cancelled` or `skipped`, or the execution no longer exists | a **new** run with a new `execution_id`, no replay header |
| `failed` with an error starting `lease_expired:` (no result arrived before the slot expired, so the run may still report back) | the original receipt until the agent's timeout + 5 minutes after the failure; after that, a new run |

A non-receipt result (a completed sync reply) always replays. Scheduler-issued keys (`sched:…`) are never reclaimed, and a request for an approval-gated skill is answered by its approval record first.

```bash
# 1. Dispatch async with a key
curl -s -X POST http://localhost:8000/api/agents/my-agent/task \
  -H "Authorization: Bearer <token>" -H "Idempotency-Key: report-2026-10-06" \
  -H "Content-Type: application/json" \
  -d '{"message": "Summarize the latest reports", "async_mode": true}'
# -> 200 {"status": "accepted", "execution_id": "<first-id>", "async_mode": true, ...}

# 2. Check the outcome
curl -s -H "Authorization: Bearer <token>" \
  http://localhost:8000/api/agents/my-agent/executions/<first-id>
# -> {"status": "failed", ...}

# 3. Re-send the identical request: a new run, no X-Idempotent-Replay header
curl -s -X POST http://localhost:8000/api/agents/my-agent/task \
  -H "Authorization: Bearer <token>" -H "Idempotency-Key: report-2026-10-06" \
  -H "Content-Type: application/json" \
  -d '{"message": "Summarize the latest reports", "async_mode": true}'
# -> 200 {"status": "accepted", "execution_id": "<second-id>", ...}
```

Checking the status tells you **whether** to retry; it cannot make a retry safe. Anything the failed run already did (a message sent, a file written) may happen again in the new run — effect de-duplication is per execution, and the new run has a new `execution_id`. Two identical retries that arrive together start one new run.

Wired boundaries: `/api/agents/{name}/chat`, `/api/agents/{name}/task`, `/api/agents/{name}/fan-out`, `/api/agents/{name}/voip/call`, `/api/agents/{name}/data/import`, `/api/paid/{agent_name}/chat` (always keyed on the payment signature plus message, so a different client key never forks the execution), [webhook triggers](webhook-triggers.md) (key auto-derived from token + body when the header is absent), and the MCP `chat_with_agent` / `fan_out` tools (deterministic key derived from the call arguments).

## See Also

- [Authentication](authentication.md) -- JWT token usage and login flow
- [Agent API](agent-api.md) -- Agent lifecycle and configuration endpoints
- [Backend API Docs](http://localhost:8000/docs) -- Interactive Swagger documentation
