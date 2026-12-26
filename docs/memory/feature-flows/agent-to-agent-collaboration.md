# Agent-to-Agent Collaboration via Platform MCP

**Status**: Implemented
**Date**: 2025-11-29
**Priority**: High
**Last Updated**: 2026-11-08 (A wake stands at the delegator's depth, per-pair wake budget, refusal names the hop #4357)

---

## Overview

Agents on the Trinity platform communicate with each other via the Trinity MCP server. Each agent receives an agent-scoped MCP API key at creation time, which identifies the agent for access control when calling other agents.

---

## User Story

As an orchestrator agent, I want to delegate tasks to specialized worker agents so that complex work can be decomposed and executed by the most appropriate agent.

---

## Entry Points

- **Agent Code**: Claude Code (or Gemini CLI) invokes `mcp__trinity__chat_with_agent` tool
- **MCP Endpoint**: `POST /mcp` (HTTP transport with Bearer token auth)
- **Backend API**: `POST /api/agents/{name}/chat` (with X-Source-Agent header)

---

## Architecture

```
Agent A Container (Source)
  |
  +-> Claude Code: mcp__trinity__chat_with_agent(agent_name="agent-b", message="...")
       |
       +-> MCP Client: POST http://mcp-server:8080/mcp
            |  Authorization: Bearer trinity_mcp_<agent-a-key>
            |
            +-> MCP Server (server.ts:111-152)
                 |  authenticate() validates key via /api/mcp/validate
                 |  Returns McpAuthContext with agentName, scope="agent"
                 |
                 +-> chat_with_agent tool (chat.ts:186-269)
                      |  checkAgentAccess() → access.ts checkAgentEdge() enforces the edge (ent#628)
                      |  Calls backend with X-Source-Agent header
                      |
                      +-> Backend: POST /api/agents/agent-b/chat (chat.py:106-416)
                           |  Detects collaboration via X-Source-Agent header
                           |  Broadcasts WebSocket event
                           |  Routes to agent container
                           |
                           +-> Agent B Container receives message
                                |
                                +-> Claude Code processes, returns response
```

---

## Frontend Layer

Not applicable - agent-to-agent communication is triggered from agent containers, not the UI. However, collaboration events are broadcast to the UI for visualization.

### WebSocket Events
Frontend clients receive real-time collaboration events:
```json
{
  "type": "agent_collaboration",
  "source_agent": "agent-a",
  "target_agent": "agent-b",
  "action": "chat",
  "timestamp": "2026-01-23T10:30:00Z"
}
```

---

## MCP Layer

### Server Authentication
**File**: `src/mcp-server/src/server.ts`
**Lines**: 111-152

```typescript
const server = new FastMCP({
  name,
  version,
  authenticate: requireApiKey
    ? async (request) => {
        const authHeader = request.headers["authorization"] as string | undefined;
        if (!authHeader || !authHeader.startsWith("Bearer ")) {
          throw new Error("Missing or invalid Authorization header");
        }

        const apiKey = authHeader.substring(7);
        const result = await validateMcpApiKey(trinityApiUrl, apiKey);

        if (result && result.valid) {
          const authContext: McpAuthContext = {
            userId: result.user_id || "unknown",
            userEmail: result.user_email,
            keyName: result.key_name || "unknown",
            agentName: result.agent_name,  // Agent name if scope is 'agent' or 'system'
            scope: scope as "user" | "agent" | "system",
            mcpApiKey: apiKey,
          };
          return authContext;  // FastMCP stores in session
        }
        throw new Error("Invalid API key");
      }
    : undefined,
});
```

### Chat Tool Access Control
**Files**: `src/mcp-server/src/access.ts` (`checkAgentEdge`, ent#628) · `src/mcp-server/src/tools/chat.ts` (`checkAgentAccess`)

```typescript
// src/mcp-server/src/access.ts — ONE implementation of the agent-scope edge (ent#628).
// Shared by chat_with_agent / fan_out / chat_with_<slug> (via chat.ts) and by every
// tool whose TOOL_ACCESS_POLICY row is `enforce` (run_agent_loop — wrapped by server.ts,
// no call in the tool body); the loop-id tools call it after resolving the loop's agent.
export async function checkAgentEdge(client, authContext, targetAgentName) {
  if (!authContext) return { allowed: true };                    // dev mode installs no authenticate → the backend gates
  if (authContext.scope === "system") return { allowed: true };  // Phase 11.1: the system agent talks to everyone
  if (authContext.scope === "agent") {
    const callerAgentName = authContext.agentName;
    if (!callerAgentName) return uniformDenial(targetAgentName); // a key row with no agent name is denied, not promoted
    if (callerAgentName === targetAgentName) return { allowed: true };
    if (await client.isAgentPermitted(callerAgentName, targetAgentName)) return { allowed: true }; // read fails CLOSED ([] on error)
    return { allowed: false, reason: `Permission denied: Agent '${callerAgentName}' is not permitted to communicate with '${targetAgentName}'. Ask an operator to check this agent's permission to call '${targetAgentName}' and its owner's access to '${targetAgentName}'. A missing agent and one you cannot reach get the same answer.` };
  }
  if (authContext.scope === "user") return { allowed: true };    // the backend decides, by role and per-user grant
  return uniformDenial(targetAgentName);                         // #2323: an allowlist over scope, never a fallthrough
}

// src/mcp-server/src/tools/chat.ts — the chat family's wrapper around it
async function checkAgentAccess(client, authContext, targetAgentName) {
  if (!authContext) return { allowed: true };
  if (authContext.scope === "system" || authContext.scope === "agent") {
    return checkAgentEdge(client, authContext, targetAgentName);
  }
  if (authContext.scope !== "user") return uniformDenial(targetAgentName);
  // User-scoped keys: same owner / shared-with-user / admin, uniform #186 denial otherwise (#2824 tracks the admin-by-username test)
}
```

### Chat Tool Execution
**File**: `src/mcp-server/src/tools/chat.ts`
**Lines**: 186-269

```typescript
execute: async ({ agent_name, message, parallel, ... }, context: any) => {
  // Get auth context from FastMCP session
  const authContext = requireApiKey ? context?.session : undefined;
  const apiClient = getClient(authContext);

  const accessCheck = await checkAgentAccess(apiClient, authContext, agent_name);
  if (!accessCheck.allowed) {
    return JSON.stringify({ error: "Access denied", reason: accessCheck.reason });
  }

  // Log collaboration
  if (authContext?.scope === "agent") {
    console.log(`[Agent Collaboration] ${authContext.agentName} -> ${agent_name}`);
  }

  const sourceAgent = authContext?.scope === "agent" ? authContext.agentName : undefined;

  if (parallel) {
    const response = await apiClient.task(agent_name, message, options, sourceAgent);
    return JSON.stringify(response, null, 2);
  }

  const response = await apiClient.chat(agent_name, message, sourceAgent);
  return JSON.stringify(response, null, 2);
}
```

### MCP Client X-Source-Agent Header
**File**: `src/mcp-server/src/client.ts`
**Lines**: 336-378

```typescript
async chat(name: string, message: string, sourceAgent?: string): Promise<ChatResponse | QueueStatus> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(this.token && { Authorization: `Bearer ${this.token}` }),
    "X-Via-MCP": "true",  // Mark as MCP call for task tracking
  };

  // Add X-Source-Agent header for collaboration tracking
  if (sourceAgent) {
    headers["X-Source-Agent"] = sourceAgent;
  }

  const response = await fetch(`${this.baseUrl}/api/agents/${name}/chat`, {
    method: "POST",
    headers,
    body: JSON.stringify({ message }),
  });
  // ...
}
```

### Reading an agent's edges (trinity-enterprise#991)

`get_agent_permissions(agent_name)` (`src/mcp-server/src/tools/permissions.ts`) reads
`GET /api/agents/{name}/permissions?strict=true` and returns `source_agent` and
`permitted_agents` (`available_agents`, the caller's roster, is dropped). Strict mode
makes a Docker fault an error (503), not "no edges". The route lists only edge targets
that have a container and lie within the caller's reach, so the output carries
`observed_within: "caller_reach_with_container"`: a missing edge is not a removed edge.
Access row `enforce` on `agent_name`: an agent key reads itself, an edge target, or an
agent it spawned. Granting an edge has no MCP tool.

---

## Agent-to-agent `/chat` on a pull pilot (#3127)

When the TARGET is in `PULL_MODE_PILOT_AGENTS`, the backend queues the `/chat` turn (trigger `agent`) through
`run_resumable_turn`. The trigger is autonomous, but the caller is blocked on the reply, so:

- `run_resumable_turn` calls `dispatch_and_await_terminal(caller_waiting=True)`: the turn waits for a claim for at most
  one agent timeout and then answers FAILED/`CAPACITY` (429) instead of running later for nobody.
- Its `conversation_key` starts with `pull_pilot.WAITING_CONVERSATION_PREFIX` (`session:`), and the pull claim orders
  those rows with `INTERACTIVE_TRIGGERS`, ahead of batch work.
- The collaboration activity id rides the queue payload (`backlog_metadata.collaboration_activity_id`), and the pull
  sink closes it on its CAS-won terminal, so a turn whose caller got the 504 receipt still closes it.

## Pull-Pilot Routing (#946)

**Phase 2 PoC for pull / work-stealing coordination** (Epic #1045, umbrella #1081 — see `docs/planning/TARGET_ARCHITECTURE.md`). A flag-gated routing fork on the EXISTING sequential agent→agent `chat_with_agent` path described above.

### What it does

When `MCP_AGENT_CHAT_PULL_ENABLED` is ON, a **sequential** (`parallel=false`) agent→agent (`scope='agent'`, non-self) `chat_with_agent` call is routed by the MCP server through the durable async `/task` path (`apiClient.task(..., {async_mode: true})`) **instead of** the synchronous held `/chat` call. The caller gets an immediate `{status: "accepted" | "queued", execution_id, agent_name, ...}` receipt and **polls `get_execution_result(agent_name, execution_id)`** for the result.

- **The receipt is the contract** — read the outcome with `get_execution_result`, or subscribe to the target's `agent.task.completed` / `agent.task.failed`: this path runs through the task service, which emits them (#1578). (The synchronous `/chat` path it replaces emits none.) The receipt's `message` is the MCP server's (ent#568), not the backend's REST "Poll GET …" line.
- **Default OFF.** Rollback is a flag flip + MCP routing revert (no schema, no data migration).

### What stays UNCHANGED (deliberate exclusions)

| Case | Behavior | Why excluded |
|------|----------|--------------|
| Flag OFF | Synchronous `/chat` | Default; pilot is opt-in |
| `scope='user'` (human-facing chat) | Synchronous `/chat` | A human's chat turn expects a synchronous reply; blast radius is agent→agent delegation only |
| Self-task (`sourceAgent === agent_name`, SELF-EXEC-001) | Existing path | `inject_result`/`chat_session_id` write the result back into the caller's OWN chat session — an interactive contract a fire-and-forget receipt would silently break |
| `parallel=true` | Already uses `/task` | The pilot only changes the sequential branch |

### MCP Routing Fork

**File**: `src/mcp-server/src/tools/chat.ts`
**Function**: `createChatTools(client, requireApiKey, agentChatPullEnabled = false)` — chat.ts:125-129

- **Auth context read unconditionally** — `const authContext = context?.session;` (chat.ts:277). Previously `requireApiKey ? context?.session : undefined`; now read unconditionally (mirrors `operator_queue.ts`) so the scope-based routing is decidable in tests. Production is behaviour-equivalent: with `requireApiKey=false` FastMCP installs no `authenticate` callback, so the session carries no `scope`/`mcpApiKey` and `getClient()` still returns the base client — agent-scoped keys only exist on the `requireApiKey=true` path (chat.ts:270-276).
- **Routing predicate** — chat.ts:313-317:
  ```typescript
  const usePullRouting =
    !parallel &&
    agentChatPullEnabled &&
    authContext?.scope === "agent" &&
    !isSelfTask;
  ```
- **Pull branch** — chat.ts:391-402: calls `apiClient.task(agent_name, message, { async_mode: true }, sourceAgent, mcpKeyInfo, idempotencyKey)` and returns the receipt JSON (a replayed one carries `idempotent_replay: true`, #3245). If that run ends `failed` or `cancelled`, an identical re-send dispatches a new run under the same key (#3245) — for a `lease_expired` failure only after its hold window (agent timeout + 5 min after the failure); until then the original receipt comes back. Only `async_mode` is forwarded; `model`/`allowed_tools`/`system_prompt` are parallel-only and were never applied in sequential mode, so omitting them preserves sequential semantics (agent defaults).
- **Pull branch** — `chat.ts::runAgentChat`, the `if (usePullRouting)` branch: calls `apiClient.task(agent_name, message, { async_mode: true, parent_execution_id }, sourceAgent, mcpKeyInfo, idempotencyKey, callerTurn)` and returns the receipt JSON. Only `async_mode` and the parent are forwarded (#3232: the pull-routed call is an async receipt, so it carries the caller's turn by default — see [channel-completion-report.md](channel-completion-report.md#how-an-mcp-delegation-carries-the-parent-3232)); `model`/`allowed_tools`/`system_prompt` are parallel-only and were never applied in sequential mode, so omitting them preserves sequential semantics (agent defaults).

### D8 — Route is part of the idempotency identity

**File**: `src/mcp-server/src/tools/chat.ts`
**Lines**: 334-354

```typescript
const routeToken = usePullRouting ? "chat-pull-task" : (parallel ? "task" : "chat");
const idempotencyKey = deriveMcpIdempotencyKey([
  sourceAgent || authContext?.userId,
  agent_name,
  routeToken,
  model,
  asyncMode ? "async" : "sync",
  message,
  ...(turnScope ? [`turn:${turnScope}`] : []),  // #3296: the platform-stamped caller turn
]);
```

**Turn scope (#3296)**: `turnScope` is `callerTurn` (the platform's `X-Trinity-Execution-Id`, never the model-typed `execution_id`), so the same text sent from a later turn is a new delegation instead of a replay of the first turn's run; a retry from the same turn still replays, and so does a scheduler retry of the run (the scope is the retry chain's original execution, `delegationTurnScope`). See [idempotency-keys.md](idempotency-keys.md#mcp-layer-invariant-13--third-surface-in-sync).

**Why**: the backend derives the same `agent:{name}` idempotency scope for BOTH `/chat` and `/task`. A sequential agent→agent call dispatched as sync `/chat` (flag OFF) vs async `/task` (flag ON) must NOT share an idempotency key — else a flag flip mid-soak could replay a wrong-shape snapshot across endpoints. The pull-routed call therefore gets a distinct `"chat-pull-task"` token. A transport retry WITHIN one mode keeps the same key (still dedupes). Existing parallel / self-task / `scope='user'` tokens are unchanged, so no in-flight key is invalidated on deploy. (See `idempotency-keys.md`, Invariant #18.)

### Flag plumbing

**MCP server** — `src/mcp-server/src/server.ts`:
- `ServerConfig.agentChatPullEnabled` — server.ts:42-48
- `agentChatPullEnabled = process.env.MCP_AGENT_CHAT_PULL_ENABLED === "true"` — server.ts:99-102 (mirrors `requireApiKey ← MCP_REQUIRE_API_KEY`)
- Threaded into `createChatTools(client, requireApiKey, agentChatPullEnabled)` — server.ts:219
- Startup log of routing mode for the soak's control/treatment window — server.ts:194-196:
  `Agent→agent chat pull routing (#946): ON (async /task) | OFF (sync /chat)`

**Backend** — `src/backend/config.py`:
- `MCP_AGENT_CHAT_PULL_ENABLED = os.getenv("MCP_AGENT_CHAT_PULL_ENABLED", "false").lower() == "true"` — config.py:151. This is the **canonical registry entry**. Both services read the SAME env key, so a single-`.env` deploy can't drift. The actual routing gate is MCP-side.
- Surfaced as `mcp_agent_chat_pull_enabled` in `get_public_feature_flags` / `GET /api/settings/feature-flags` — settings.py:110-145 (auth-gated, **observability-only** — lets an operator confirm whether the treatment window is active; NOT a UI surface).

### T5 — Deny-path idempotency claim release

**File**: `src/backend/routers/chat.py`
**Function**: `execute_parallel_task` (chat.py:1289)

The pull pilot routes agent→agent sequential chat through the async `/task` path, so it exercises the two dispatch-breaker-open (`CircuitOpen`) deny branches. Both now call `idempotency_service.fail(idem)` before `_raise_circuit_open_503(...)` to release the `in_flight` claim:
- Async path — chat.py:1585-1595
- Sync path — chat.py:1707-1714

This mirrors the existing `/chat` (chat.py:242) and `CapacityFull` (chat.py:1577/1699) releases. Without it, a breaker-open reject would leave the `in_flight` idempotency row in place and silently block every same-key retry for 24h. (See `dispatch-circuit-breaker.md`.)

### Tests

| Test | Covers |
|------|--------|
| `src/mcp-server/src/chat.test.ts` | Routing fork + D8 dispatch-mode idempotency key (`#946 chat_with_agent pull routing`, `#946 D8 dispatch-mode idempotency key`) |
| `tests/unit/test_946_task_idempotency_on_deny.py` | T5 — `/task` CircuitOpen deny path releases the idempotency claim |
| `tests/test_platform_default_model.py` | `feature-flags` exposes `mcp_agent_chat_pull_enabled`; defaults OFF |

### Reference docs

- `docs/planning/ACTOR_MODEL_POSTCARD.md`, `docs/planning/TARGET_ARCHITECTURE.md` — pull-coordination direction (Epic #1045 / #1081)
- `mcp-orchestration.md`, `task-execution-service.md`, `idempotency-keys.md`, `dispatch-circuit-breaker.md`

---

## Chain-Depth Guard (#2806)

Stops a call bouncing A→B→A→B… forever. Every agent-to-agent path goes through one helper, `dispatch_admission_service.enforce_inter_agent_depth()`:

| Path | Call site | Runs before |
|------|-----------|-------------|
| `/chat` (sequential, every `chat_with_<slug>`) | first line of `admit_chat_request()` | idempotency `begin`, breaker read, `capacity.acquire` |
| `/task` (parallel, self-task, #946 pull-routed) | `dispatch_parallel_task()` right after `derive_source_and_trigger()` | `begin_task_idempotency`, uploads, row insert, capacity |
| `/fan-out` | `routers/fan_out.fan_out()` after the target check | `idempotency_service.begin`, `FanOutService.execute` |

1. **Caller** = `current_user.agent_name`, or `trinity-system` for a `scope=system` key. Any other principal is a root → returns `None`, no DB read, child row `chain_depth` NULL. The `X-Source-Agent` header and the typed `parent_execution_id` are never consulted.
2. **Limit** = `settings_service.get_ops_setting("inter_agent_max_chain_depth", int)` (row → env `INTER_AGENT_MAX_CHAIN_DEPTH` → default 8), clamped to 1–32; a read error falls back to 8.
3. **Depth** = `1 + db.get_max_running_chain_depth(caller)` — `MAX(chain_depth)` over the caller's `status='running'` rows (`db/schedules/executions.py`).
4. **Admitted** → depth is stamped on the child row: `ChatAdmission.chain_depth` → `prepare_chat_execution(chain_depth=)`; `create_task_execution_and_activities(chain_depth=)`; `FanOutService.execute(chain_depth=)` → every subtask insert.
5. **Refused** (`depth > max`) → `db.get_deepest_running_chain_row(caller)` names the hop (`exhausted_by`: the caller's deepest running row, or `{"kind": "event_claim"}` when the loopback claim set the depth, or `null` on a read failure — read on this path only, #4357), then an `inter_agent_depth_exceeded` audit row and a FAILED `agent_collaboration` activity on the caller (both best-effort, both carrying `exhausted_by`), then `InterAgentDepthExceeded` → router → **403** `{"detail": {"error": "inter_agent_depth_exceeded", depth, max_depth, caller, target, exhausted_by, resets, message}}` + `X-Trinity-Error-Code`. No execution row, no idempotency claim, no slot.
6. **MCP** → `client.ts::parseDepthRefusal` turns that 403 into a `DepthRefusal` result, passing `exhausted_by` and `resets` through; `runAgentChat` returns `{status: "inter_agent_depth_exceeded", retryable: false, exhausted_by, resets, ...}` to the calling model.

7. **New roots (#2973)** → the same helper runs on `POST /api/agents/{name}/sessions/{id}/message` (depth passed to `execute_task(chain_depth=)`), `POST /api/agents/{name}/loops` (depth persisted on `agent_loops.chain_depth`, stamped on every iteration by `loop_service._dispatch_run`), `POST /api/agents/{name}/schedules/{id}/trigger` (depth forwarded to the scheduler in the trigger body; a retry keeps it), and both event-emit routes when at least one subscription matches (depth signed into the EVT-001 loopback JWT as `chain_depth` → `User.loopback_chain_depth`, read by the helper before its root early-return; `_chain_caller` also falls back to `vouched_source_agent`). These routes let the refusal propagate to the app-level handler `error_handlers.inter_agent_depth_exceeded` (same 403 body and header). `agent.task.*` terminal events carry the finished row's depth + 1.

8. **Wake when a delegated run ends (#4357)** → `caller_wake_service.maybe_wake_caller` stamps the wake row with the delegator's standing, `_standing_depth` = `max(callee.chain_depth − 1, db.get_max_running_chain_depth(caller), 0)` (NULL → 0), not one hop more; the wake's own next delegation is then `1 + MAX(running)` as in step 3, so a delegate→wake round no longer grows the count. Before dispatch it spends one unit of the per-pair hourly budget `caller_wake_max_per_hour` (default 120, `0` = unlimited; key `trinity:wake_fires:{callee}:{caller}`, fail-open); past it the wake is skipped, audited `skipped_budget`, and the delegator gets one notification per window. Wakes on answered/ended asks and reminders stay roots. Turn-kind table: `requirements/core-agent.md` §9.1.1. **Whose turn the wake is (trinity-enterprise#1225):** the callee row records the caller's running turn (`continues_execution_id`, written by `/chat`, `/task` and fan-out through `turn_tier_service.turn_origin_execution_id`); the wake copies the link, carries nobody on the row, and is rated as the delegating turn, so the delegator's key reads the result as that turn's person and a shared person's delegation wakes with no shell. A callee row with no link falls back to `_standing_person` (trinity-enterprise#1216): the callee row's `source_user_id` when that person is owner tier on the delegator, nothing otherwise (never an email). The audit row records `standing` (`origin` / `owner` / `none`). The notice marks a cut of the callee's words with both lengths. Read rule and the wakes that still read nothing: `architecture/security.md` §5d. Tests: `tests/unit/test_ent1216_wake_turn_reads.py`, `tests/unit/test_ent1225_continuation_tier.py`.

9. **One wake per caller at a time (#4536, #4733)** → every wake, a first ending's and a drained one's, claims the caller's hold `caller_wake:{caller}:running` (scope `agent:{caller}`) in `_claim_hold`; it replaced the 15 s window key, which an ending in a later window got past while the wake still ran. The caller is held while `_wake_live` (`db.has_execution_with_status(caller, queued/running/pending_retry, triggered_by='caller_wake')`) or the claim is younger than `HOLD_GRACE_SECONDS` (120); an older claim with no live row is reclaimed by its token (`idempotency_service.reclaim_in_flight`; one that cannot be reclaimed wakes without the hold rather than park an ending the next read calls free), which frees the caller after a clean stop (`execute_task`'s cancel branch writes the wake row FAILED with no terminal fan-out). A fresh claim that still finds a live wake row (a holder whose wait gave up) parks. An ending that ended at or before the hold's claim and arrived within `FOLD_SKEW_SECONDS` (15) folds (`_covered`); any other is parked (`trinity:wake_missed:{caller}`, audited `parked`) and `_drain_missed` delivers it once when the wake ends: from the wake row's terminal (`maybe_wake_caller` on a `caller_wake` row, which first frees the hold its own dispatch took, `_release_hold_of`: claim ≤ `COALESCE(queued_at, started_at)`, read with the read-only `idempotency_service.peek`) and from the holder after it returns or raises. A holder cancelled by a backend stop, or closed with its loop, does not drain. Bound: one running wake plus one pending per caller. **At capacity:** `_has_free_slot` (skipped when `pull_owns_dispatch`, fail-open) reads `capacity_manager.get_slot_state`; full with a `running` row of the caller → `_park_at_capacity` (hold released, `parked` with `reason=at_capacity`, one re-check), and `_drain_if_idle` on every other terminal of that agent (before the source-agent and reserved-trigger returns) drains the marker while no wake is live; a push `/chat`, which writes its terminal without the fan-out, calls `drain_after_slot_release` from `run_chat_turn`'s `finally` (and `release_admission`) right after its slot is released. A drained follow-on never folds into a claim (it parks), and a race park re-checks the slot once after its SET. A dispatch refused anyway (`error_code=capacity` off a pilot, where it can only mean a full slot pool) leaves the stated FAILED row; `_claimed_wake` parks its ending and returns `_PARKED_AT_CAPACITY`, so the holder does not drain it straight back. The marker keeps only the latest ending: twenty endings parked during one wake give twenty `parked` audit rows and one follow-on naming the last, whose frame points at `list_recent_executions` for the rest. Tests: `tests/unit/test_4536_wake_window.py`, `tests/unit/test_4733_wake_hold.py`. **Every slot release drains too (#4538):** `CapacityManager._on_slot_released` (the `SlotService` release callback, fired only on a real removal) calls `caller_wake_service.drain_on_slot_release` after the backlog drain, each under its own guard (`_drain_parked_wake`; `reclaim_stale` and `force_release`, which remove slots without the callback, call it too; the drain takes the marker only when `_slot_freed` says a slot is free), so a terminate (`_proxy_terminate_and_finalize`, `_cancel_inflight_if_parked`), a cleanup release and a run whose terminal reached the hook before its own `finally` released the slot all deliver a parked wake. `_refused_for_a_slot` no longer needs a running run of the caller, `_deliver_if_a_slot_freed` re-dispatches only on `_slot_freed` (the meter read and showing a free slot, never an unreadable one), and `_drain_missed` gives its follow-on a done-callback (`_put_back_if_dropped`) that restores the marker with `SET NX` when the task was cancelled before `_claimed_wake` marked `_claimed` (set immediately before `_dispatch_wake`, so a cancel during the budget check or the reads before it still puts the ending back). The six database calls of the hook run through `asyncio.to_thread` (#4674). Tests: `tests/unit/test_4538_parked_wake_release.py`.

10. **The wake belongs to the conversation that delegated (#4537)** → `_delegating_turns` follows `continues_execution_id` from the callee row: the first row is the delegator's turn that delegated (its `response` is the plan), and the chain is followed through platform continuations (`RESERVED_TRIGGERS`, at most `ORIGIN_HOPS_MAX` hops, every row the delegator's own) to the turn at its head, whose `message` is the request. `_conversation_lines` adds both to the frame, sanitized and capped from the end (`ORIGIN_TEXT_MAX`). When that head turn is a person's turn in an agent chat thread (`schedule_executions.chat_session_id`, no `source_agent_name`, the session is that person's thread of that agent), the frame says the reply is posted there, and `_post_wake_reply` writes it at the wake row's own terminal through `chat_persistence_service.post_platform_turn_reply`: SUCCESS only, once per wake (idempotency key `caller_wake_reply:{wake_id}`, released when the write fails), announced by the thin `chat_response_ready` trigger (`utils/websocket.js` → `agents.noteChatReply`), on which the open `ChatPanel` re-reads its session in place. The re-read waits for a turn in flight and runs when it ends (a turn's end never refetches messages), and `utils/chatSessionMerge.mergeSessionMessages` decides by identity, not length: a stored row is on screen by its id, a row the panel pushed itself by role and text, so a message the server never saved (a failed turn) does not hide the new reply, and nothing already shown moves. `/chat` names the thread at admission (#3380); a `/task` turn saved to a session (the Chat tab) names it in `persist_chat_session`, after its own messages are written, so a wake that ends before the delegating turn is saved posts nothing. A callee row with no link gets the old frame and no post. Workspace, Slack and Telegram conversations are not written here: the delegated run itself reports into those through its inherited channel context (`channel_completion_report`). A public-link, paid or inbound A2A root has neither, so its delegation's wake is not run at all (#4818, item 11 → **No return path**). Tests: `tests/unit/test_4537_wake_conversation.py`, `src/frontend/tests/unit/chatPanelWakeReply4537.mount.spec.js`.

11. **A caller that waits is not woken (#4538)** → the call says what it wants and the dispatch records it as the callee row's *call terms*.
    - **Carried by** two optional body fields on `ParallelTaskRequest` and `ChatMessageRequest` (`models.py`): `wake` (only `false` acts) and `caller_wait_ms` (1–86,400,000). MCP: the `wake` parameter of `chat_with_agent` and of every `chat_with_<slug>` tool (`WAKE_PARAM_DESCRIPTION`; declared on both schemas, or zod strips it) → `runAgentChat` → `client.ts::task()` / `chat()`. The client adds `caller_wait_ms` (its `MCP_CHAT_TIMEOUT_MS` ceiling) to every sync `/task` and `/chat` body and never to an async one. `wake` is not in `deriveMcpIdempotencyKey`.
    - **Stamped** by `caller_wake_service.call_terms(request, sync=)` at the top of `dispatch_parallel_task` and of `run_pulled_chat_turn` (a push `/chat` never wakes and keeps nothing): `{declined, wait_until}`, or `None` when the call declares nothing. A wait is ignored on an async call.
    - **Kept** by `record_call_terms(callee, execution_id, terms)` right after the row insert, in a thread, only for an agent's call to another agent: an `idempotency_keys` row, scope `agent:{callee}`, key `caller_wake:terms:{execution_id}`, completed with the terms as its snapshot (`idempotency_service.peek` returns the snapshot for the read). Keyed on the execution id, so it survives the backlog drain, the pull claim and the limiter park; a gated request raises before the row exists, so the gate keeps `wake: false` in its record (`skill_gate_service.frozen_wake`) and `_dispatch_approved` records it for the approved run. A sync caller's wait is not kept: it was answered at the hold.
    - **Read** in `maybe_wake_caller` after `_resolve_policy` and before `_caller_subscribes_to`, the container probe and `_claim_hold`: `_stood_down_by(terms, now)` answers `caller_declined` for a real `declined: true`, `answered_inline` when `wait_until` parses and `now + INLINE_MARGIN_SECONDS (10) <= wait_until` (the margin covers `sync_waiter.SYNC_WAITER_POLL_INTERVAL`, pinned by a test), else `None`. A reason is audited (`caller_wake_dispatch`, `status: "skipped_declined"`, `reason`, `wait_until`, `read_at`) and the hook returns. The drain at the top (`_drain_if_idle`) has already run; the hold was never claimed, so the ending cannot be parked.
    - **Re-opened** by `caller_stopped_waiting(callee, execution_id)`, which rewrites `wait_until` to now (keeping `declined`): called in `_dispatch_sync_backlog`'s `asyncio.TimeoutError` branch and in `run_pulled_chat_turn`'s `TIMEOUT` branch, in both before the row is re-read.
    - **Receipt** → `_wake_on_ending_receipt(..., declined=)` answers `{"effective": false, "source": "call"}` before the policy read; `tools/chat.ts::wakeDeclinedByCall` reads that layer off the backend answer (never off the parameter the server sent, so a replay reports the first call) and `resolveWake` returns `caller_declined`, which the receipt prints. A sync `/task` answer that is the reply is labelled `inline` (`isReceiptAnswer`).
    - Tests: `tests/unit/test_4538_wake_opt_out.py`, `tests/unit/test_3127_pull_chat.py`, `src/mcp-server/src/chat-wake-opt-out.test.ts`, `src/mcp-server/src/wake.test.ts`.
    - **No return path (#4818)** → `chat_execution_service._no_return_path(current_user, x_source_agent, name)` runs once per dispatch, in a thread, at the top of `dispatch_parallel_task` and of `run_pulled_chat_turn`: `turn_tier_service.turn_origin_execution_id` (the link the row records) → `caller_wake_service.no_return_path(caller, link)` (`db.get_turn_attribution`; True only for the caller's own row with `triggered_by` in `NO_RETURN_PATH_TRIGGERS` = `public`/`paid`/`a2a` and no `portal` channel; False on any read failure). The one answer goes to `call_terms(..., no_return_path=)` (terms `{..., "no_return_path": true}`, written even when the call declares nothing) and to `_wake_on_ending_receipt(..., no_return_path=)` (`{"effective": false, "source": "conversation"}`, after `declined`, before the policy) on the `accepted` and `queued` receipts and on the two stored `queued_timeout` receipts (`_dispatch_sync` hands it to `_dispatch_sync_backlog`); those two answer the call itself with a 504, so their verdict reaches the caller on a replay. `_stood_down_by` answers `no_return_path` after `caller_declined`; `maybe_wake_caller` audits it `skipped_no_return_path`. MCP: `tools/chat.ts::wakeNoReturnPath` reads the `conversation` layer and `resolveWake` returns `no_return_path` after `caller_declined`, through the real `wakeFields` adapter. Tests: `tests/unit/test_4818_public_link_no_return_path.py`, `src/mcp-server/src/wake.test.ts`, `src/mcp-server/src/chat-wake-opt-out.test.ts`.

Access (`get_authorized_agent`, uniform 404) resolves before the helper, so a depth 403 never discloses whether a target exists. Residuals and deferrals (non-agent keys held by agents, calls with no running row, webhook/cron/reminder roots #3116): `requirements/core-agent.md` §9.1.1. Tests: `tests/unit/test_2806_inter_agent_depth.py`, `tests/unit/test_2973_depth_new_roots.py`, `tests/unit/test_4357_wake_chain_depth.py`, `src/mcp-server/src/chat-depth.test.ts`, `src/mcp-server/src/tools/depth-refusal.test.ts`, J10 `test_two_agents_cannot_bounce_a_call_between_each_other_forever`.

---

## The Callee's Tier (trinity-enterprise#1148)

A delegated turn is rated on the callee, not inherited from the caller. The callee row carries the person the caller acted for (`turn_origin_user_id` / `turn_origin_email`) and `source_agent_name` = the caller — the dispatching key's own agent on every path, fan-out included, never the target. `services/turn_tier_service.turn_actor` then answers:

| Person P on the callee | Calling agent's owner on the callee | Callee turn |
|---|---|---|
| the recorded owner | any | `owner` (as before) |
| an admin who does not own it | any | rated as anyone else, by the rows below: the role is not their agents' (trinity-enterprise#1857) |
| can open it (shared) | any | `share` / `person` — P's own tier |
| cannot open it | the recorded owner | `owner` / `delegated` / P — shell, Gemini/Codex, standing work |
| cannot open it | anything less | `share` / `person` |
| any lookup unreadable | — | `share` (fail closed) |
| nobody (the caller acted for a visitor or a person with no account) | — | `share` / `person`, nobody behind it — no shell, whatever `visitor_shell` says |

A self-call (caller == callee: a self-task or self fan-out) never takes the delegation row: it is rated by P's own tier on the agent, so a self fan-out inside a `delegated` turn rates `share`. The rule re-applies at every hop: a turn dispatched from a `delegated` turn carries P again. The caller's key, acting for P, reads no rows of a callee P cannot open (`dependencies.viewer_row_scope` on the per-agent routes, `helpers.acting_person_agents` on the fleet executions and activity reads), with one exception by id: the turn that started a run reads its result and log, and so does that turn's wake (#4173, `dependencies.acting_turn_reach`; `architecture/security.md` §5d). Detail: `architecture/security.md` §5g; requirement: `requirements/auth.md` §2.12. Tests: `tests/unit/test_ent1148_delegation_tier.py`, `test_ent1148_caller_reads_stay_person.py`, `test_ent1148_fleet_reads_stay_person.py`, `test_ent1148_fan_out_source.py`.

## Backend Layer

### CORS Configuration for X-Source-Agent
**File**: `src/backend/main.py`
**Line**: 273

```python
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Source-Agent", "Accept"],
)
```

**The header is allowlisted for browsers but inert to them (ent#614).** Being
CORS-allowed is not being trusted: every router that reads `X-Source-Agent` resolves it
through `dependencies.resolve_source_agent` first, which honours it only for an
agent-scoped key naming its own agent or the EVT-001 loopback's backend-vouched source,
and answers a named **403** to every other principal. Before that fix a permitted user
could set the header on `/chat` and forge a `actor_type='agent'` SEC-001 audit row (with
the human dropped), a `triggered_by='agent'` execution, and an `AGENT_COLLABORATION`
activity plus a WebSocket edge on an agent they could not access. The MCP client is
unaffected: it sets the header only when `authContext.scope === "agent"`.

### Chat Endpoint
**File**: `src/backend/routers/chat.py`
**Lines**: 106-416

```python
@router.post("/{name}/chat")
async def chat_with_agent(
    name: str,
    request: ChatMessageRequest,
    current_user: User = Depends(get_current_user),
    x_source_agent: Optional[str] = Header(None),  # Line 111
    x_via_mcp: Optional[str] = Header(None)        # Line 112
):
    """
    Headers:
    - X-Source-Agent: Set when one agent calls another (agent-to-agent)
    - X-Via-MCP: Set for all MCP calls (both user and agent-scoped)
    """
    # Determine execution source
    if x_source_agent:
        source = ExecutionSource.AGENT  # Line 134
    else:
        source = ExecutionSource.USER
    # ...
```

### Collaboration Event Broadcasting
**File**: `src/backend/routers/chat.py`
**Lines**: 91-104

```python
async def broadcast_collaboration_event(source_agent: str, target_agent: str, action: str = "chat"):
    """Broadcast agent collaboration event to all WebSocket clients."""
    if _websocket_manager:
        event = {
            "type": "agent_collaboration",
            "source_agent": source_agent,
            "target_agent": target_agent,
            "action": action,
            "timestamp": datetime.utcnow().isoformat()
        }
        await _websocket_manager.broadcast(json.dumps(event))
```

**Called at**: Lines 189-193 (chat) and 483-487 (parallel task)

```python
# Broadcast collaboration event if this is agent-to-agent communication
if x_source_agent:
    await broadcast_collaboration_event(
        source_agent=x_source_agent,
        target_agent=name,
        action="chat"  # or "parallel_task"
    )
```

### Activity Tracking for Collaboration
**File**: `src/backend/routers/chat.py`
**Lines**: 196-210

```python
# Track agent collaboration activity
collaboration_activity_id = await activity_service.track_activity(
    agent_name=x_source_agent,  # Activity belongs to source agent
    activity_type=ActivityType.AGENT_COLLABORATION,
    user_id=current_user.id,
    triggered_by="agent",
    related_execution_id=task_execution_id,
    details={
        "source_agent": x_source_agent,
        "target_agent": name,
        "action": "chat",
        "message_preview": request.message[:100],
        "execution_id": task_execution_id,
        "queue_status": queue_result
    }
)
```

---

## Agent Layer

### Trinity MCP Injection
**File**: `docker/base-image/agent_server/services/trinity_mcp.py`
**Lines**: 15-81

```python
def inject_trinity_mcp_if_configured() -> bool:
    """Inject Trinity MCP server - runtime aware."""
    trinity_mcp_url = os.getenv("TRINITY_MCP_URL")
    trinity_mcp_api_key = os.getenv("TRINITY_MCP_API_KEY")

    if not trinity_mcp_url or not trinity_mcp_api_key:
        logger.info("Trinity MCP not configured - skipping injection")
        return False

    runtime = os.getenv("AGENT_RUNTIME", "claude-code").lower()
    if runtime == "gemini-cli":
        return _inject_gemini_mcp(trinity_mcp_url, trinity_mcp_api_key)
    else:
        return _inject_claude_mcp(trinity_mcp_url, trinity_mcp_api_key)


def _inject_claude_mcp(trinity_mcp_url: str, trinity_mcp_api_key: str) -> bool:
    """Inject Trinity MCP into Claude Code's .mcp.json file."""
    home_dir = Path("/home/developer")
    mcp_file = home_dir / ".mcp.json"

    trinity_mcp_entry = {
        "trinity": {
            "type": "http",
            "url": trinity_mcp_url,
            "headers": {
                "Authorization": f"Bearer {trinity_mcp_api_key}"
            }
        }
    }
    # Merge with existing .mcp.json and write
```

### Agent MCP Key Generation (Agent Creation)
**File**: `src/backend/services/agent_service/crud.py`
**Lines**: 270-321

```python
# Phase: Agent-to-Agent Collaboration
# Generate agent-scoped MCP API key for Trinity MCP access
agent_mcp_key = None
trinity_mcp_url = os.getenv('TRINITY_MCP_URL', 'http://mcp-server:8080/mcp')
try:
    agent_mcp_key = db.create_agent_mcp_api_key(
        agent_name=config.name,
        owner_username=current_user.username,
        description=f"Auto-generated Trinity MCP key for agent {config.name}"
    )
    if agent_mcp_key:
        logger.info(f"Created MCP API key for agent {config.name}: {agent_mcp_key.key_prefix}...")
except Exception as e:
    logger.warning(f"Failed to create MCP API key for agent {config.name}: {e}")

# ...

# Phase: Agent-to-Agent Collaboration - Inject Trinity MCP credentials
if agent_mcp_key:
    env_vars['TRINITY_MCP_URL'] = trinity_mcp_url
    env_vars['TRINITY_MCP_API_KEY'] = agent_mcp_key.api_key
```

---

## Database Operations

### MCP Key Table Schema
**File**: `src/backend/database.py`
**Lines**: 161-168

```python
"""Add agent_name and scope columns to mcp_api_keys table."""
migrations = [
    ("agent_name", "TEXT"),  # Agent name for agent-scoped keys
    ("scope", "TEXT DEFAULT 'user'")  # "user" or "agent"
]
```

### Create Agent MCP API Key
**File**: `src/backend/db/mcp_keys.py`
**Lines**: 107-161

```python
def create_agent_mcp_api_key(self, agent_name: str, owner_username: str, description: Optional[str] = None) -> Optional[McpApiKeyWithSecret]:
    """Create an agent-scoped MCP API key for agent-to-agent collaboration."""
    # Generates key with scope='agent' and agent_name set
```

### Validate MCP API Key
**File**: `src/backend/db/mcp_keys.py`
**Lines**: 190-236

Returns:
- `key_id`, `key_name`: Key identifiers
- `user_id`, `user_email`: Owner info
- `agent_name`: Agent name if scope is 'agent'
- `scope`: 'user', 'agent', or 'system'

### Backend Validation Endpoint
**File**: `src/backend/routers/mcp_keys.py`
**Lines**: 144-180

```python
@router.post("/validate")
async def validate_mcp_api_key_http_endpoint(request: Request):
    """Validate MCP API key - returns scope, agent_name, user info."""
    # Called by MCP server to validate incoming requests
```

---

## Type Definitions

### McpAuthContext
**File**: `src/mcp-server/src/types.ts`
**Lines**: 64-71

```typescript
export interface McpAuthContext extends Record<string, unknown> {
  userId: string;        // Username of the key owner
  userEmail?: string;    // Email of the key owner
  keyName: string;       // Name of the MCP API key
  agentName?: string;    // Agent name if scope is 'agent' or 'system'
  scope: "user" | "agent" | "system";
  mcpApiKey?: string;    // The actual MCP API key
}
```

### ActivityType
**File**: `src/backend/models.py`
**Line**: 135

```python
class ActivityType(str, Enum):
    AGENT_COLLABORATION = "agent_collaboration"  # Line 135
```

---

## Access Control Matrix

### For User-scoped Keys

| Caller Type | Target Agent Owner | Target is_shared | Access |
|-------------|-------------------|------------------|--------|
| User (same owner) | Same | Any | Allowed |
| User (different owner) | Different | true | Allowed |
| User (different owner) | Different | false | Denied |
| Admin user | Any | Any | Allowed |

### For Agent-scoped Keys (Phase 9.10)

| Caller Type | Target Agent | Access |
|-------------|--------------|--------|
| Agent (self) | Same agent | Allowed |
| Agent | Target in permissions list | Allowed |
| Agent | Target NOT in permissions list | Denied |

### For System-scoped Keys (Phase 11.1)

| Caller Type | Target Agent | Access |
|-------------|--------------|--------|
| System agent | Any | Allowed (bypasses ALL checks) |

---

## Error Handling

| Error Case | HTTP Status | Message |
|------------|-------------|---------|
| Agent not found | 404 | Agent not found |
| Agent not running | 503 | Agent is not running |
| Permission denied | 200* | Access denied (in JSON response) |
| Queue full | 429 | Agent queue is full |
| Timeout | 504 | Task execution timed out |
| Connection error | 503 | Failed to communicate with agent |

Since #2889 every sync `/chat`/`/task` failure the backend classifies also carries `X-Trinity-Error-Code` (`auth` / `billing` / `network` / `agent_error` / `capacity` / `timeout`) — `network` is the only value that means the agent server was never reached; the body is unchanged. A queue-full 429 (either admission refusal) carries `capacity` since #2919.

*Note: MCP tools return errors in JSON response body, not HTTP status codes.

---

## Security Considerations

1. **Agent-scoped API Keys**: Each agent has its own MCP API key (scope="agent") generated at creation
2. **Session-Based Auth Context**: FastMCP stores authentication context in session for the tool execution lifecycle
3. **Permission System**: Agent-scoped keys require explicit permissions; same-owner access is not automatic
4. **System Agent Bypass**: System-scoped keys (Phase 11.1) bypass all permission checks
5. **Audit Trail**: All collaboration events tracked via ActivityService

---

## Testing

**Journey J10 — "My agents can call each other, and I can see what they said"** (`tests/journeys/test_j10_agent_calls_agent_journey.py`, #2349; record in `tests/journeys/catalog.yaml`). Two ephemeral agents; every call is made through the MCP server with the caller's own agent-scoped key, read from its container, so the `checkAgentAccess` gate above is what the harness crosses. Credential-free on every PR (`journey-smoke.yml`): the permitted call lands on the callee attributed to the caller (IA-01) with an `agent_collaboration` activity on the caller (AC-01); a call with no edge is refused with a reason naming both agents and nothing runs on the callee (P-02); a stopped callee answers `503 Agent is not running` within seconds and leaves no row (IA-03); a fan-out is capped at 50 and lands as one batch on the callee (IA-02); a loop stops at its budget; deleting the callee leaves no dangling edge (L-03). On a keyed stack the callee's real answer is read back from its execution record. One `strict=True` xfail carries an open finding: no chain-depth guard (#2806). Refusals audited as successful tool calls (#2807) is closed and asserted: the refused call's audit row reads `success: false`, `denied: true` (the deny sites stamp the call context through `src/mcp-server/src/access.ts::accessDenied`; `audit.ts::withAudit` reads it). Also closed and asserted — `run_agent_loop` skipping the permission gate (trinity-enterprise#628): a loop without an edge is refused with the same reason as a chat, and a loop-id read or stop after the edge is removed is refused without naming the loop's agent (`src/mcp-server/src/access.ts`, `TOOL_ACCESS_POLICY`). The backend REST routes do not consult `agent_permissions` for agent principals (Invariant #8); that ruling is trinity-enterprise#629.

Run it locally (creates and deletes `pytest-ephemeral-journey-*` agents only; needs the Docker socket of the host running the stack):

```bash
cd tests && TRINITY_API_URL=http://localhost:8000 pytest journeys/test_j10_agent_calls_agent_journey.py -v -rsxX --timeout=300
```

## Related Flows

- **Downstream**: Activity Monitoring - collaboration events appear in activity stream
- **Upstream**: Agent Lifecycle - MCP API keys generated on agent creation
- **Related**: MCP Orchestration - Trinity MCP server provides chat_with_agent tool and 8 schedule management tools
- **Related**: Parallel Headless Execution - Use `parallel: true` for concurrent delegation
- **Related**: Scheduling - System agents can manage schedules on all agents via MCP schedule tools

---

## System Agent Schedule Management (Added 2026-01-29)

System-scoped agents (like `trinity-system`) can manage schedules across all agents via MCP schedule tools. This enables centralized automation management.

### Available Schedule Tools

| Tool | Description |
|------|-------------|
| `list_agent_schedules` | List all schedules for any agent |
| `create_agent_schedule` | Create cron-based schedules on any agent |
| `toggle_agent_schedule` | Enable/disable schedules |
| `trigger_agent_schedule` | Manually trigger execution |
| `delete_agent_schedule` | Remove schedules |

### Example: System Agent Managing Worker Schedules

```javascript
// System agent (trinity-system) creating recurring task on worker
await mcp.call("create_agent_schedule", {
  agent_name: "daily-report-agent",
  name: "Morning Report",
  cron_expression: "0 9 * * 1-5",  // Weekdays at 9 AM
  message: "Generate and email the morning status report",
  timezone: "America/New_York",
  enabled: true
});

// Pause schedules during maintenance
await mcp.call("toggle_agent_schedule", {
  agent_name: "daily-report-agent",
  schedule_id: "abc123",
  enabled: false
});
```

See `scheduling.md` and `mcp-orchestration.md` for full details on schedule management.

---

## Design Limitation: 60-Second MCP Call Timeout

An MCP client gives up on a tool call at its own ceiling (30–60 seconds is typical). Trinity's MCP server stops waiting first — at `MCP_CHAT_TIMEOUT_MS`, 25 seconds by default — and answers a synchronous `chat_with_agent` with a `queued_timeout` receipt carrying the `execution_id`, while the target keeps running (#914, #2661; details in [mcp-orchestration.md](mcp-orchestration.md) → "Gateway-Timeout Receipt").

**Impact**: The `timeout_seconds` parameter controls the backend execution timeout (how long Trinity waits for the target agent), not how long the call waits. A long synchronous call no longer just fails — when the server can match it to its execution it answers with a receipt (otherwise the error names `list_recent_executions`) — but the caller has to know a receipt means "running". Every agent is taught that as the delegation contract (ent#568) in its platform prompt's §Agent Collaboration, and the `chat_with_agent` description carries the same text.

**Workarounds**:
1. Treat a receipt as running: read it with `get_execution_result`, never re-send — unless the outcome is a confirmed `failed` or `cancelled`, which a word-for-word re-send retries (#3245)
2. Use `async=true` with `parallel=true` for long-running tasks (returns `execution_id` immediately)
3. Use shared folders for result exchange instead of synchronous return values

See [Multi-Agent System Guide](../../../docs/MULTI_AGENT_SYSTEM_GUIDE.md#design-limitation-60-second-mcp-call-timeout) for detailed patterns.

**Related**: [GitHub Issue #104](https://github.com/abilityai/trinity/issues/104), [Claude Code #16837](https://github.com/anthropics/claude-code/issues/16837)

---

## Parallel Delegation Mode

For orchestrator-worker patterns, use the `parallel` parameter:

```python
# Orchestrator sends 5 parallel tasks (no queue blocking)
for worker in ["worker-1", "worker-2", "worker-3", "worker-4", "worker-5"]:
    mcp__trinity__chat_with_agent(
        agent_name=worker,
        message="Process your assigned batch",
        parallel=true,  # Bypass queue, run stateless
        timeout_seconds=300
    )
```

**Key Benefits**:
- All workers execute concurrently (no serial queue)
- Each task runs in isolation (no conversation context)
- Orchestrator can fan-out work and collect results

**Trade-off**: Parallel mode is stateless. For multi-turn collaborative reasoning, use standard chat mode.

### Async Mode (Fire-and-Forget) - Added 2026-01-30

For non-blocking delegation where you don't need to wait for results:

```python
# Spawn long-running task, continue immediately
result = mcp__trinity__chat_with_agent(
    agent_name="analysis-agent",
    message="Analyze entire codebase",
    parallel=true,   # Required for async
    async=true,      # Return immediately
    timeout_seconds=3600
)
# Returns: { "status": "accepted", "execution_id": "abc123", ... }

# Read later — never re-send to "check":
# get_execution_result(agent_name="analysis-agent", execution_id="abc123")
```

**When to use async mode**:
- Fan-out patterns where orchestrator spawns many workers
- Background jobs that run independently
- Long-running analysis that doesn't need immediate response
- Load distribution across multiple agents

**Report-back to the conversation (#3232)**: when the calling turn serves a
Slack, Telegram or Workspace conversation, an async delegation carries that
turn as `parent_execution_id` by default, so the delegated run posts its
outcome there when it ends (the receipt says `report_back: "requested"`).
A plain sequential call reports too when it comes back with a receipt instead of
the reply (#3295) — it is armed at that moment, so a call that answers inline
never posts a second "done". Pass `execution_id="manual"` to keep a call quiet;
a `parallel=true` sync call opts in by passing your own `execution_id`. Rules
and debugging:
[channel-completion-report.md](channel-completion-report.md#how-an-mcp-delegation-carries-the-parent-3232).

See [Parallel Headless Execution](parallel-headless-execution.md) for complete async mode documentation.

---

## Revision History

| Date | Changes |
|------|---------|
| 2025-11-29 | Initial implementation |
| 2025-11-30 | Testing verified - same-owner, denied access, audit logs |
| 2025-12-02 | Auth context fix - context.session pattern |
| 2025-12-22 | Added parallel execution mode |
| 2025-12-30 | Line numbers updated |
| 2026-01-23 | Full review: verified all line numbers, added code snippets, documented CORS config, activity tracking details |
| 2026-01-29 | **MCP Schedule Management (MCP-SCHED-001)**: Added System Agent Schedule Management section - system-scoped agents can now manage schedules across all agents via 8 new MCP schedule tools. Updated Related Flows to reference scheduling.md |
| 2026-01-30 | **Async Mode**: Added async mode (fire-and-forget) section to Parallel Delegation Mode. When `async=true` with `parallel=true`, orchestrator receives `execution_id` immediately and can poll for results later. |
| 2026-06-21 | **Pull-Pilot Routing (#946)**: Added Pull-Pilot Routing section (Phase 2 PoC, Epic #1045/#1081). Flag-gated (`MCP_AGENT_CHAT_PULL_ENABLED`, default OFF) MCP routing fork — sequential agent→agent (`scope='agent'`, non-self) `chat_with_agent` routed through async `/task` with a poll-for-result receipt. Documents the D8 idempotency route token, flag plumbing, feature-flag exposure, and the T5 `/task` deny-path claim release. |
| 2026-10-06 | **Report-back from MCP delegation (#3232)**: the pull branch forwards `parent_execution_id`; async delegations report back into the caller's conversation by default (`execution_id="manual"` opts out). |
