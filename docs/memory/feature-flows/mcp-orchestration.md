# Feature: MCP Orchestration

## Overview
External integration layer allowing Claude Code instances to manage Trinity agents via the Model Context Protocol (MCP). Exposes 55 tools for agent lifecycle, chat, system management, credential management (CRED-002), subscription management (SUB-001), SSH access, skills, schedule management, tag management, monitoring (MON-001), and notifications through a FastMCP server with Streamable HTTP transport.

**Important**: Agent chat via MCP (`chat_with_agent` tool) goes through the [Execution Queue System](execution-queue.md) with graceful 429 handling for busy agents.

## User Story
As a Claude Code user (head agent), I want to use MCP tools to create, manage, and communicate with Trinity sub-agents so that I can orchestrate multiple specialized agents for complex tasks.

## Entry Points
- **External MCP Client**: Claude Code via `.mcp.json` configuration
- **MCP Endpoint**: `http://localhost:8080/mcp` (local) or `http://your-server-ip:8007/mcp` (production)
- **API Key Management UI**: `src/frontend/src/views/ApiKeys.vue`

---

## Architecture Flow

```
┌─────────────────────────────────────────┐
│           Head Agent (Claude)           │
│  Uses MCP tools to orchestrate agents   │
└────────────────────┬────────────────────┘
                     │ MCP Protocol (Streamable HTTP)
                     │ Authorization: Bearer <API_KEY>
                     ▼
┌─────────────────────────────────────────┐
│         Trinity MCP Server              │
│      (FastMCP @ port 8080/8007)         │
│   src/mcp-server/src/server.ts          │
│                                         │
│  ┌────────────────────────────────┐   │
│  │  FastMCP authenticate callback │   │
│  │  validates API key, returns    │   │
│  │  McpAuthContext stored in      │   │
│  │  context.session               │   │
│  └────────────────────────────────┘   │
└────────────────────┬────────────────────┘
                     │ HTTP API (REST)
                     │ Bearer Token (MCP API Key)
                     ▼
┌─────────────────────────────────────────┐
│       Trinity Backend API               │
│       (FastAPI @ port 8000/8005)        │
│                                         │
│  ┌────────────────────────────────┐   │
│  │  get_current_user() dependency │   │
│  │  validates MCP API key and     │   │
│  │  returns User object           │   │
│  └────────────────────────────────┘   │
└────────────────────┬────────────────────┘
                     │ Docker API / HTTP Proxy
                     ▼
┌─────────────────────────────────────────┐
│         Agent Containers                │
│   Running Claude Code instances         │
└─────────────────────────────────────────┘
```

---

## Authentication Flow (Critical)

### 1. MCP Client → MCP Server Authentication (`server.ts:114-151`)

When a request arrives at the MCP server:

```typescript
// FastMCP authenticate callback - validates API key
authenticate: requireApiKey
  ? async (request) => {
      // Extract API key from Authorization header
      const authHeader = request.headers["authorization"] as string | undefined;
      if (!authHeader || !authHeader.startsWith("Bearer ")) {
        throw new Error("Missing or invalid Authorization header");
      }

      const apiKey = authHeader.substring(7);

      // Validate against Trinity backend
      const result = await validateMcpApiKey(trinityApiUrl, apiKey);

      if (result && result.valid) {
        // Create auth context object (stored in FastMCP session)
        const authContext: McpAuthContext = {
          userId: result.user_id || "unknown",
          userEmail: result.user_email,
          keyName: result.key_name || "unknown",
          agentName: result.agent_name,  // For agent-to-agent
          scope: result.scope as "user" | "agent",
          mcpApiKey: apiKey,  // Store for backend API calls
        };
        return authContext;  // FastMCP stores this in session
      }

      throw new Error("Invalid API key");
    }
  : undefined,
```

**Key Points**:
- FastMCP's `authenticate` callback is called **per-request**
- Returns `McpAuthContext` object (not boolean)
- FastMCP stores this in `context.session` for tool execution
- **Request-scoped**: Each request gets its own auth context (no race conditions)

### 2. Tool Execution with Auth Context (`agents.ts:202-248`)

Tools receive auth context via FastMCP's context parameter:

```typescript
execute: async (args: {...}, context: any) => {
  // Get auth context from FastMCP session (set by authenticate callback)
  const authContext = requireApiKey ? context?.session : undefined;

  console.log("[CREATE_AGENT] Auth context:", {
    userId: authContext?.userId,
    userEmail: authContext?.userEmail,
    scope: authContext?.scope,
    hasMcpApiKey: !!authContext?.mcpApiKey,
  });

  // Create new client authenticated with user's MCP API key
  const apiClient = getClient(authContext);

  // Call backend (apiClient has user's MCP key as Bearer token)
  const agent = await apiClient.createAgent(config);
  return JSON.stringify(agent, null, 2);
}
```

**getClient() Helper** (`agents.ts:25-38`):
```typescript
const getClient = (authContext?: McpAuthContext): TrinityClient => {
  if (authContext?.mcpApiKey) {
    // Create new client instance authenticated with user's MCP API key
    const userClient = new TrinityClient(client.getBaseUrl());
    userClient.setToken(authContext.mcpApiKey);
    return userClient;
  }
  // Fall back to admin-authenticated client
  return client;
};
```

### 3. MCP Server → Backend API Call (`client.ts:103-155`)

TrinityClient includes MCP API key in request:

```typescript
private async request<T>(method: string, path: string, body?: unknown, isRetry: boolean = false): Promise<T> {
  if (!this.token) {
    throw new Error("Not authenticated. Call authenticate() first or setToken().");
  }

  const headers: Record<string, string> = {
    Authorization: `Bearer ${this.token}`,  // MCP API key
  };

  console.log(`[CLIENT] ${method} ${path} - Token: ${this.token.substring(0, 20)}...`);

  const response = await fetch(`${this.baseUrl}${path}`, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });

  // Handle 401 - attempt re-authentication once
  if (response.status === 401 && !isRetry) {
    console.log("Token expired, attempting re-authentication...");
    const success = await this.reauthenticate();
    if (success) {
      return this.request<T>(method, path, body, true);
    }
  }
}
```

### 4. Backend Validates MCP API Key (`dependencies.py:104-155`)

FastAPI dependency validates incoming Bearer token:

```python
async def get_current_user(request: Request, token: str = Depends(oauth2_scheme)) -> User:
    """
    FastAPI dependency to get the current authenticated user.
    Validates JWT token OR MCP API key and returns User object.
    """
    credentials_exception = HTTPException(...)

    # Try JWT token first
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
        # ... return User object
    except PyJWTError:
        # JWT failed, try MCP API key
        pass

    # Try MCP API key authentication
    mcp_key_info = db.validate_mcp_api_key(token)
    if mcp_key_info:  # Returns dict if valid, None if invalid
        user_email = mcp_key_info.get("user_email")
        user_id = mcp_key_info.get("user_id")  # This is actually username, not DB id

        # Get full user record - try email first, then username
        user = db.get_user_by_email(user_email) if user_email else db.get_user_by_username(user_id)
        if user:
            return User(...)

    # Both JWT and MCP key failed
    raise credentials_exception
```

**Key Implementation Detail**: Line 139 checks `if mcp_key_info:` - `validate_mcp_api_key()` returns dict if valid, `None` if invalid

### 5. Agent Creation with Correct Owner

Agent is registered with correct user:

```python
# Line 376 - After container creation
db.register_agent_owner(config.name, current_user.username)
```

`current_user` comes from `get_current_user()` dependency, which now correctly returns the user who owns the MCP API key.

---

## The Bug That Was Fixed

### Problem: Race Condition with Module-Level State

**Before** (BROKEN):
```typescript
// ❌ Module-level variable - shared across all requests
let currentAuthContext: McpAuthContext | undefined = undefined;

// authenticate callback
if (result && result.valid) {
  currentAuthContext = authContext;  // Race condition!
  return true;
}

// Tool execution
const authContext = currentAuthContext;  // Wrong user!
```

**Issue**: Module-level `currentAuthContext` was shared across all concurrent requests:
- Request A (user1) sets `currentAuthContext = user1`
- Request B (user2) sets `currentAuthContext = user2` (overwrites!)
- Request A reads `currentAuthContext` → gets user2's context
- Agent created by user1 gets assigned to user2 (or last authenticated user)

### Solution: FastMCP Session Mechanism

**After** (FIXED):
```typescript
// ✅ No module-level state

// authenticate callback
if (result && result.valid) {
  return authContext;  // FastMCP stores in request-scoped session
}

// Tool execution
const authContext = context?.session;  // Each request has own context
```

**Key Benefits**:
- Auth context is **request-scoped** (stored in FastMCP's session)
- No shared state between concurrent requests
- Each tool execution gets the correct user's context
- Thread-safe by design

---

## MCP Server Layer

### Server Configuration (`src/mcp-server/src/server.ts:78-113`)
```typescript
export async function createServer(config: ServerConfig = {}) {
  const {
    name = "trinity-orchestrator",
    version = "1.0.0" as const,
    trinityApiUrl = process.env.TRINITY_API_URL || "http://localhost:8000",
    trinityApiToken = process.env.TRINITY_API_TOKEN,
    trinityUsername = process.env.TRINITY_USERNAME || "admin",
    trinityPassword = process.env.TRINITY_PASSWORD,  // #692: no default; throws below when unset and not in API-key mode
    port = parseInt(process.env.MCP_PORT || "8080", 10),
    requireApiKey = process.env.MCP_REQUIRE_API_KEY === "true",
  } = config;
}
```

**Note**: As of issue #692, the prior `|| "changeme"` fallback on `trinityPassword` has been removed. If `MCP_REQUIRE_API_KEY=false`, `TRINITY_API_TOKEN` is unset, AND `TRINITY_PASSWORD` is unset, the server now throws on startup rather than silently authenticating with a well-known password.

**Note**: When `MCP_REQUIRE_API_KEY=true` (production), NO admin credentials are needed. All backend API calls use the user's MCP API key directly. This eliminates the complexity and recurring issues with admin password authentication.

### API Key Validation (`src/mcp-server/src/server.ts:39-59`)
```typescript
async function validateMcpApiKey(
  trinityApiUrl: string,
  apiKey: string
): Promise<McpApiKeyValidationResult | null> {
  try {
    const response = await fetch(`${trinityApiUrl}/api/mcp/validate`, {
      method: "POST",
      headers: { Authorization: `Bearer ${apiKey}` },
    });

    if (response.ok) {
      return (await response.json()) as McpApiKeyValidationResult;
    }
    return null;
  } catch (error) {
    console.error("Failed to validate MCP API key:", error);
    return null;
  }
}
```

### Tool Registration (`src/mcp-server/src/server.ts:156-192`)
```typescript
// Register agent management tools (11 tools)
const agentTools = createAgentTools(client, requireApiKey);
server.addTool(agentTools.listAgents);
server.addTool(agentTools.getAgent);
// ... more tools

// Register chat tools (3 tools)
const chatTools = createChatTools(client, requireApiKey);
server.addTool(chatTools.chatWithAgent);
// ...

// Register system management tools (4 tools)
const systemTools = createSystemTools(client, requireApiKey);

// Register documentation tools (1 tool)
const docsTools = createDocsTools();

console.log(`Registered ${totalTools} tools`);
```

---

## MCP Tools (39 total)

### Agent Management (`src/mcp-server/src/tools/agents.ts`) - 16 tools

| Tool | Line | Parameters | Backend Endpoint |
|------|------|------------|------------------|
| `list_agents` | 44-79 | `{}` | `GET /api/agents` |
| `get_agent` | 84-98 | `{name}` | `GET /api/agents/{name}` |
| `get_agent_info` | 103-145 | `{name}` | `GET /api/agents/{name}/info` |
| `create_agent` | 150-249 | `{name, type?, template?, resources?, tools?, mcp_servers?, custom_instructions?}` | `POST /api/agents` |
| `delete_agent` | 254-281 | `{name}` | `DELETE /api/agents/{name}` |
| `start_agent` | 286-301 | `{name}` | `POST /api/agents/{name}/start` |
| `stop_agent` | 306-321 | `{name}` | `POST /api/agents/{name}/stop` |
| `list_templates` | 326-339 | `{}` | `GET /api/templates` |
| `get_credential_status` | 344-362 | `{name}` | `GET /api/agents/{name}/credentials/status` |
| `inject_credentials` | 365-392 | `{name, files}` | `POST /api/agents/{name}/credentials/inject` |
| `export_credentials` | 395-416 | `{name}` | `POST /api/agents/{name}/credentials/export` |
| `import_credentials` | 420-442 | `{name}` | `POST /api/agents/{name}/credentials/import` |
| `get_credential_encryption_key` | 446-462 | `{}` | `GET /api/credentials/encryption-key` |
| `get_agent_ssh_access` | 466-503 | `{agent_name, ttl_hours?, auth_method?}` | `POST /api/agents/{name}/ssh-access` |
| `deploy_local_agent` | 506-607 | `{archive, credentials?, name?}` | `POST /api/agents/deploy-local` |
| `initialize_github_sync` | 611-686 | `{agent_name, repo_owner, repo_name, create_repo?, private?, description?}` | `POST /api/agents/{name}/git/initialize` |

> **CRED-002 Update (2026-02-05)**: The old `reload_credentials` tool has been replaced with 4 new credential management tools:
> - `inject_credentials` - Directly inject files into agent workspace
> - `export_credentials` - Export to encrypted `.credentials.enc` file
> - `import_credentials` - Import from encrypted `.credentials.enc` file
> - `get_credential_encryption_key` - Get platform encryption key for local agents

> **Who is shown these tools (trinity-enterprise#719):** a tool whose route takes a human-only rule is listed only to the keys that rule admits (`access.ts::humanOnlyToolAccess`). `export_credentials`, `inject_credentials`, `rename_agent`, `initialize_github_sync` and `set_agent_github_pat` are listed to a person's own `user` key; `import_credentials` to no key; `get_credential_encryption_key` to `user` and `system` keys. Agent-scoped keys are shown none of them.

### Chat Tools (`src/mcp-server/src/tools/chat.ts`)

| Tool | Line | Parameters | Backend Endpoint |
|------|------|------------|------------------|
| `chat_with_agent` | 132-270 | `{agent_name, message, parallel?, model?, allowed_tools?, system_prompt?, timeout_seconds?}` | `POST /api/agents/{name}/chat` or `/task` |
| `get_chat_history` | 275-292 | `{agent_name}` | `GET /api/agents/{name}/chat/history` |
| `get_agent_logs` | 297-326 | `{agent_name, lines?}` | `GET /api/agents/{name}/logs` |
| `fan_out` | 390-590 | `{agent_name, tasks[], timeout_seconds?, max_concurrency?, model?, system_prompt?, allowed_tools?}` | `POST /api/agents/{name}/fan-out` |
| `get_fan_out_result` | `tools/executions.ts` | `{agent_name, fan_out_id}` | `GET /api/agents/{name}/fan-out/{fan_out_id}` (#2670) |
| `cancel_execution` | `tools/executions.ts` | `{agent_name, execution_id}` | `POST /api/agents/{name}/executions/{id}/terminate`, then `GET …/executions/{id}` read-back (trinity-enterprise#1480) |

> **Chain-depth refusal (#2806)**: when the backend refuses an agent-to-agent hop with 403 `inter_agent_depth_exceeded`, `client.chat` / `task` / `fanOut` return a typed `DepthRefusal` (`parseDepthRefusal`) instead of throwing, and `chat_with_agent` (sequential, parallel, pull-routed) and `fan_out` return `{status: "inter_agent_depth_exceeded", agent, depth, max_depth, retryable: false, message}`. Any other 403 still throws `API error (403)`. Since #2973 `run_agent_loop`, `trigger_agent_schedule` and `emit_event` render the same refusal through `client.ts::depthRefusalFromError`. Tests: `src/mcp-server/src/chat-depth.test.ts`, `src/mcp-server/src/tools/depth-refusal.test.ts`.

> **Per-agent timeout fallback (#418, 2026-04-20)**: For `chat_with_agent` (when `parallel=true`) and `fan_out`, `timeout_seconds` is fully optional with **no default**. When omitted, the backend falls back to the target agent's configured `execution_timeout_seconds` (TIMEOUT-001; default 900s, max 7200s). Previously, the Zod schema defaulted to `600`, which silently capped inter-agent invocations below the per-agent setting.

### System Tools (`src/mcp-server/src/tools/systems.ts`)

| Tool | Line | Parameters | Description |
|------|------|------------|-------------|
| `deploy_system` | 44-100 | `{manifest, dry_run?}` | Deploy multi-agent system from YAML |
| `list_systems` | 105-133 | `{}` | List deployed systems grouped by prefix |
| `restart_system` | 138-167 | `{system_name}` | Restart all agents in system |
| `get_system_manifest` | 172-202 | `{system_name}` | Export system as YAML manifest |
| `teardown_system` | ent#454 | `{system_name, dry_run?, agents?, strict?}` | Remove a deployed system — deploy's inverse. A **license-blind proxy** over an entitlement-gated route: it degrades rather than throws, keeping 404 (module absent on this build) / 403 (unentitled, or an agent key on a human-only verb) / 503 (membership unverified, retryable) distinct, and returns a `failed` report that arrives as a 500 AS a result. `dry_run` defaults to **`true`** — the opposite of `deploy_system`, because an unwanted preview costs a round trip and an unwanted execute costs a fleet |
| `apply_system` | ent#695 | `{manifest, dry_run?}` | Reconcile a live instance to a manifest: posts to `POST /api/systems/apply` and returns the plan (dry run) or the apply report, including a 409 / 503 / 500 report AS a result. `dry_run` defaults to **`true`**. On a build without apply mode (404 / 405) it returns `not_available` and never falls back to `deploy_system`, which is create-only and would add `_2` copies of existing members. Human-only: listed and callable only for a person's user-scoped key |

### Documentation Tools (`src/mcp-server/src/tools/docs.ts`)

| Tool | Line | Parameters | Description |
|------|------|------------|-------------|
| `get_agent_requirements` | 97-109 | `{}` | Get Trinity Compatible Agent Guide |

### Tag Tools (`src/mcp-server/src/tools/tags.ts`) - ORG-001 Phase 3

| Tool | Line | Parameters | Description |
|------|------|------------|-------------|
| `list_tags` | 40-54 | `{}` | List all unique tags with agent counts |
| `get_agent_tags` | 59-77 | `{agent_name}` | Get tags for a specific agent |
| `tag_agent` | 82-118 | `{agent_name, tag}` | Add a tag to an agent (with validation) |
| `untag_agent` | 123-145 | `{agent_name, tag}` | Remove a tag from an agent |
| `set_agent_tags` | 150-189 | `{agent_name, tags}` | Replace all tags for an agent |

See [Agent Tags & System Views](agent-tags.md) for full tag system documentation.

### Schedule Tools (`src/mcp-server/src/tools/schedules.ts`) - 8 tools

| Tool | Parameters | Backend Endpoint |
|------|------------|------------------|
| `list_agent_schedules` | `{agent_name}` | `GET /api/agents/{name}/schedules` |
| `create_agent_schedule` | `{agent_name, name, cron_expression, message, timezone?, enabled?, description?, timeout_seconds?, allowed_tools?}` | `POST /api/agents/{name}/schedules` |
| `get_agent_schedule` | `{agent_name, schedule_id}` | `GET /api/agents/{name}/schedules/{id}` |
| `update_agent_schedule` | `{agent_name, schedule_id, ...fields}` | `PUT /api/agents/{name}/schedules/{id}` |
| `delete_agent_schedule` | `{agent_name, schedule_id}` | `DELETE /api/agents/{name}/schedules/{id}` |
| `toggle_agent_schedule` | `{agent_name, schedule_id, enabled}` | `POST /api/agents/{name}/schedules/{id}/enable` or `/disable` |
| `trigger_agent_schedule` | `{agent_name, schedule_id}` | `POST /api/agents/{name}/schedules/{id}/trigger` |
| `get_schedule_executions` | `{agent_name, schedule_id?, limit?}` | `GET /api/agents/{name}/schedules/{id}/executions` |

> **Per-Schedule Configuration (2026-02-20)**: `create_agent_schedule` and `update_agent_schedule` now support:
> - `timeout_seconds` - Execution timeout (default 900s, options: 300, 900, 1800, 3600, 7200)
> - `allowed_tools` - Optional list of permitted tools (null = all tools allowed)

See [Agent Scheduling](scheduling.md) for full scheduling system documentation.

### Parallel Mode (Added 2025-12-22)

The `chat_with_agent` tool now supports a `parallel` parameter for stateless, concurrent execution:

```typescript
chat_with_agent({
  agent_name: "worker-1",
  message: "Process this task",
  parallel: true,              // Bypass queue, run stateless
  model: "sonnet",             // Optional: model override
  allowed_tools: ["Read"],     // Optional: tool restrictions
  system_prompt: "Be concise", // Optional: additional instructions
  timeout_seconds: 300         // Optional. Omit to use the target agent's
                               // configured execution_timeout_seconds
                               // (TIMEOUT-001; default 900s, max 7200s).
})
```

**When `parallel: true`**:
- Calls `POST /api/agents/{name}/task` instead of `/chat`
- Bypasses execution queue entirely
- Runs without `--continue` flag (no conversation context)
- Allows N concurrent tasks per agent
- Creates `schedule_executions` record (visible in Tasks tab)

**When `parallel: false` (default)** *(updated 2025-12-30)*:
- Calls `POST /api/agents/{name}/chat`
- Uses execution queue (one at a time per agent)
- Maintains conversation context by resuming a conversation by id (`--resume`, #2958; never a headless run's): the agent's own chat session for a turn that serves the owner, the caller's own for another person's direct turn, and a fresh one for every other turn (trinity-enterprise#1837, `requirements/auth.md` §2.11). An agent on an older base image that cannot keep such a turn apart gets it as a task, or the call is refused with the reason (409 `agent_image_outdated`, 502 `isolation_check_failed`; trinity-enterprise#1849). A different effective model or a `DELETE /api/chat/history` starts a fresh session
- On a pull pilot (#3127) the turn is queued and claimed by the agent's worker. Context is per `chat_sessions` row (one per agent and user; an agent key resolves to its owner, so all of one owner's agents share it), resumed from `chat_sessions.cached_claude_session_id`. A second turn of the same session waits on the resume lock for up to one turn's lock TTL, then 429 `capacity`. A full backlog answers 429 `capacity`. `DELETE /api/chat/history` clears the cached ids; the Chat tab writes the same rows, so its "New chat" also starts a fresh MCP conversation
- A turn that crosses the context limit can pay a one-off auto-compaction: recorded as `compact_metadata` on the row, summarised in the response's `execution.compaction`, and returned by `get_execution_result` (#2958)
- Agent-to-agent calls (with `X-Source-Agent` header) now create `schedule_executions` record (visible in Tasks tab)

See [Parallel Headless Execution](parallel-headless-execution.md) for full details.

### Async Mode (Fire-and-Forget) (Added 2026-01-30)

When `parallel=true`, you can additionally specify `async=true` for fire-and-forget execution:

```typescript
chat_with_agent({
  agent_name: "worker-1",
  message: "Process large dataset",
  parallel: true,              // Required for async mode
  async: true,                 // Return immediately with execution_id
  timeout_seconds: 3600        // Optional. Omit to use worker-1's configured
                               // execution_timeout_seconds (TIMEOUT-001).
})
// Returns immediately:
// {
//   "status": "accepted",
//   "execution_id": "abc123xyz",
//   "agent_name": "worker-1",
//   "message": "Accepted by 'worker-1' as abc123xyz — it may still be running or already done. Do not re-send: read the outcome with get_execution_result(agent_name=\"worker-1\", execution_id=\"abc123xyz\").",
//   "async_mode": true
// }
// The backend's own receipt says "Poll GET /api/agents/{name}/executions/{execution_id}" —
// right for a REST caller, impossible for an MCP one — so `runAgentChat` rewrites the
// `message` of an `accepted`/`queued` receipt (ent#568); every other field is untouched.
// The lead claims nothing about liveness: the backend stores this receipt as the
// idempotency snapshot at dispatch and replays it within 24 h while the run is live,
// succeeded or may still report back (a `lease_expired` failure inside its hold
// window). Since #3245 a run that ended failed/cancelled is NOT replayed — an identical
// re-send starts a new run — and a replayed answer carries `"idempotent_replay": true`
// (the client copies the backend's `X-Idempotent-Replay` header into the body; absence
// is not proof of a fresh dispatch).
```

**When `async: true` (with `parallel: true`)**:
- Backend spawns task in background thread via `asyncio.create_task()`
- Returns immediately with `execution_id` for polling
- Execution status set to "running" in database
- Read the outcome with `get_execution_result(agent_name, execution_id)` (REST: `GET /api/agents/{name}/executions/{execution_id}`)
- Background task updates execution record when complete (success/failed)
- Activities tracked and completed asynchronously

**Use cases for async mode**:
- Fan-out patterns: spawn multiple long-running tasks without waiting
- Non-blocking orchestration: orchestrator continues while workers process
- Background jobs: trigger maintenance/analysis tasks that run independently
- Load distribution: batch processing across multiple agents

**Polling for results via MCP (MCP-007)**:
```typescript
// Poll using get_execution_result MCP tool
get_execution_result({
  agent_name: "worker-1",
  execution_id: "abc123xyz"
})
// Returns: { "status": "running", ... }  -- keep polling
// Returns: { "status": "success", "response": "...", "cost": 0.05, ... }  -- done

// Also available: list_recent_executions to find execution IDs
list_recent_executions({ agent_name: "worker-1", limit: 5 })

// And: get_agent_activity_summary for monitoring
get_agent_activity_summary({ agent_name: "worker-1", hours: 24 })

// And, for the system agent / user-scoped keys only (abilityai/trinity-enterprise#653):
// a substring grep over past executions' prompt/response/error with bounded
// excerpts. Proxies an entitlement-gated enterprise route — answers
// available:false where the module is absent; agent-scoped keys never see it.
search_executions({ query: "timeout contacting", agents: ["worker-1"], hours: 168 })
```

**Polling for results via REST API**:
```bash
curl -H "Authorization: Bearer $TOKEN" \
  http://localhost:8000/api/agents/worker-1/executions/abc123xyz
```

See [Parallel Headless Execution](parallel-headless-execution.md) for implementation details.

### Dynamic GitHub Templates (Added 2025-12-30)

The `create_agent` tool now supports creating agents from **any** GitHub repository - not just pre-defined templates:

```typescript
create_agent({
  name: "my-custom-agent",
  template: "github:myorg/my-agent-repo"  // Any repo the PAT can access
})
```

**How it works**:
1. If `template` matches a pre-defined template from `list_templates`, use that configuration
2. Otherwise, parse `github:owner/repo` format and use the system GitHub PAT
3. The PAT must be configured in Settings or via `GITHUB_PAT` environment variable
4. Repository is cloned at agent startup, just like pre-defined templates

**Requirements**:
- System GitHub PAT must be configured (Settings → API Keys)
- PAT must have `repo` scope and access to the target repository
- Repository should be a valid Trinity-compatible agent (CLAUDE.md recommended)

**Template formats**:
- `github:owner/repo` - Any GitHub repository (dynamic); resolves whether or not it is in the configured browse list
- `local:template-name` - Local template from config directory (e.g. `local:scout`; ids returned by `list_templates`)

Note (#1931): `DEFAULT_GITHUB_TEMPLATE_REPOS` ships **empty**, so on a default
install `list_templates` returns local templates only until an admin curates
repos under Settings → GitHub Templates. Any `github:` id stays creatable
regardless — the browse list never gated creation.

### Queue-Aware Chat (429 Handling) - Added 2025-12-06

When the target agent's execution queue is full, the `chat_with_agent` tool returns a structured busy response instead of failing:

```typescript
// chat.ts:101-140
if ('queue_status' in response) {
    return JSON.stringify({
        status: "agent_busy",
        agent: agent_name,
        queue_status: "queue_full",
        retry_after_seconds: 30,
        message: `Agent '${agent_name}' is currently busy...`,
    }, null, 2);
}
```

**Client-side 429 handling** (`client.ts:355-370`):
```typescript
if (response.status === 429) {
    return {
        error: "Agent is busy",
        queue_status: "queue_full",
        retry_after: details.retry_after || 30,
        agent: name,
    };
}
```

### Gateway-Timeout Receipt — all three sync routes (#914 `/chat`, #2661 `/task`, #2670 `fan_out`)

A synchronous `chat_with_agent` holds the MCP-gateway → backend → agent HTTP
chain open for the whole agent run. The MCP client imposes its own 30–60s
timeout on the JSON-RPC call, so a longer task surfaced a bare `fetch failed`
while the target kept running — and a naive caller re-sent.

The MCP server therefore aborts its own fetch **first** (`MCP_CHAT_TIMEOUT_MS`,
default 25000, under the gateway ceiling) and answers with a receipt:

```jsonc
{ "status": "queued_timeout", "agent": "bdr-agent",
  "execution_id": "fZv-iXtUXSolY1wzPO7T6w",
  "message": "… Do not re-send: read the outcome with get_execution_result(agent_name=\"bdr-agent\", execution_id=\"fZv-…\"). A timeout is not a failure (#914)." }
```

**#914 covered `/chat` only.** `parallel=true, async=false` dispatches through
`client.ts::task()`, which held the fetch for `timeout_seconds + 60` (up to
7260s) with no receipt at all. #2661 closed that route.

#### Why the `/chat` matcher could not simply be reused

`/chat` is queue-serialised — roughly one non-terminal row per agent — so
"newest non-terminal MCP row wins" was near-unambiguous. **`/task` exists to run
N tasks concurrently**, and every filter that rule applied (`triggered_by`,
`source_mcp_key_id`, the recency window) is *identical* across one caller's
concurrent tasks. Mirroring it would have handed caller A the `execution_id` of
caller B's task; A then polls and acts on a well-formed **foreign** result —
silent wrong data, strictly worse than the loud error it replaced.

#### Attribution rules (one place — a fourth route must not re-derive them)

| Rule | Why |
|---|---|
| Read the `execution_id` out of an idempotency **409** rather than throwing `API error (409)` | Exact key→execution mapping the backend already sends (RELIABILITY-006) |
| Match the call's own **`message`**, not just key + trigger | The only per-call discriminator on the row |
| **>1 candidate ⇒ no receipt** | Ambiguity equals the pre-#914 behaviour; a wrong id is worse than none |
| Trigger set is **per call site** | `/chat` must not accept `self_task`: `/task` is unqueued, so such a row can be RUNNING while a `/chat` sits queued |
| Window **derived** from the timeout (`+10s`) | A fixed 30s made raising the documented `MCP_CHAT_TIMEOUT_MS` knob a silent kill-switch for every receipt |
| Recovery read separately bounded (`MCP_RECOVERY_TIMEOUT_MS`, no 401-reauth) | It spends what is left of the gateway budget; an unbounded lookup reproduces the `fetch failed` it exists to prevent |
| No match in a **narrowed** list (`X-Trinity-Read-Narrowed` on the recovery read) ⇒ its own error text | The list leaves runs out, so "none found" is not known: the work may be running, and the text says not to send it again (`/chat`, `/task` and `fan_out`) |
| `/task` recovers on `AbortError` **only** | A `TypeError` may mean the request never landed, and on this route a concurrent peer row is the normal state |

**Retry guidance the tool description now states:** an *identical* re-send is
deduplicated server-side and answers with the original `execution_id` (since
#3245, not once that run ended `failed` or `cancelled`); a
**reworded** one derives a different idempotency key and dispatches a second
execution. That asymmetry is why the opaque error was dangerous — it invited the
rewrite.

#### The delegation contract — one text on every surface (ent#568)

The receipts above only help a caller who knows what they mean. The rule is now
**one text** (`src/delegation_contract.ts`), byte-identical to
`DELEGATION_CONTRACT` in the platform prompt's §Agent Collaboration
(`tests/unit/test_ent568_delegation_contract.py` parses the TS array):

- **Where it is read.** The platform prompt (every agent, every turn), the
  `chat_with_agent` description and every dynamic `chat_with_<agent>` tool
  (verbatim — the only copy an external MCP client sees), and `fan_out` /
  `send_message`, which repeat its rule sentence (`DELEGATION_RULE`) and point at it.
- **What it says.** A receipt means the work arrived; never re-send because a
  call timed out or could not be confirmed; read with `get_execution_result` /
  `get_fan_out_result` or `set_reminder` and end the turn; an error without an
  `execution_id` is checked in `list_recent_executions` before a word-for-word
  re-send; `agent_busy` means nothing ran and is re-sent after `retry_after_seconds` (#3244: only the `capacity` 429 is `agent_busy`; any other `/chat` 429 is a `rate_limited` result naming the failed run); `pending_approval` is not
  retried, and its `message` says whether the outcome will reach the caller (#3233); `parallel=true, async=true` for long work, whose end fires
  `agent.task.*` for a subscriber (a sequential `/chat` turn fires none).
  #3245 added: after a confirmed `failed` or `cancelled`, re-send word for word
  to retry; if the same `execution_id` comes back (a `lease_expired` failure is
  held until its window ends), `set_reminder` and end the turn.
- **The 2,048-char cap.** Claude Code cuts every MCP tool description at
  `CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH` (default 2,048). #2958 (2026-09-24)
  took the `chat_with_agent` description from 2,035 to 2,424 chars, so from then
  on Claude Code cut its last paragraph — the `list_recent_executions` advice and
  "prefer `parallel=true, async=true`" — before the model read it (other
  runtimes' MCP clients were not measured). It is now a
  lead, one line of modes and the contract (2,030 chars published since #3245, which
  added the confirmed-failure bullet, raised the contract's own pin 1,650 → 1,730
  and dropped "(the primary way to use sub-agents)" from the lead); per-mode detail moved into the `parallel` / `async` /
  `timeout_seconds` parameter descriptions, which are not cut.
  `src/delegation-contract.test.ts` reads every carrying description back through
  a real `tools/list` and pins it under the cap.
- **The receipt itself.** Every `execution_id` receipt a `chat_with_*` caller
  gets carries `readNotResend(agent, execution_id)` — "Do not re-send: read the
  outcome with `get_execution_result(agent_name=…, execution_id=…)`": the
  `queued_timeout` `chat()` / `task()` write, the 409 replay, and the backend's
  own async `accepted` / `queued` and sync-`/task` `queued_timeout` snapshots,
  whose REST "poll GET …" line `runAgentChat` rewrites with a liveness-neutral
  lead. `fan_out_timeout` keeps its `get_fan_out_result` line. `chat()` now
  reuses `queuedTimeoutReceipt` (it had its own copy of the string), and the
  "concurrent-duplicate guard will kill mid-execution" claim is gone: no such
  guard exists.

**Backend counterpart (#2661):** a failed/cancelled/timed-out sync `/task` now
releases its idempotency claim (`_map_task_failure`). It previously left the
claim `in_flight` for the full 24h TTL, so a legitimate retry answered 409 for a
day against a task that had died minutes earlier — and rewording was the only
way through, which is exactly the duplicate-dispatch behaviour being fixed.
The backlog long-poll (`_dispatch_sync_backlog`) had two more exits between
`begin()` and `complete()`: a **vanished row** now releases (nothing is
running under that key), and a **long-poll timeout** first re-reads the row —
a terminal the wait missed is settled normally, while a row still
queued/running completes the claim with a `queued_timeout` receipt (the
`_queued_payload` shape). Not released, because a retry would dispatch a
second execution beside the live one; not left `in_flight`, because nothing
downstream completes it. A replay therefore answers 200 + the execution to
poll, and the row stays the single source of truth for the outcome.

#### Route three — `fan_out` (#2670)

`client.ts::fanOut()` carried the same unbounded `(timeout_seconds ?? 7200) + 60`
ceiling, and it is the route that exceeds the gateway most reliably: a fan-out
dispatches N tasks and by construction runs longer than any single one of them.

**The receipt names a `fan_out_id`, not an `execution_id`.** A batch is N rows
sharing one id, so a single execution id could only ever name one arbitrary
member of it. `{status: "fan_out_timeout", agent, fan_out_id, execution_ids,
task_count, message}`.

**Ambiguity is redefined, not reused.** #2661 refuses when more than one ROW
survives its filters, because on `/task` it cannot tell which row is the
caller's. A fan-out stamps one `fan_out_id` on all N of its rows, so finding
*any* row finds the batch and N survivors is the expected shape. The unit that
must be unambiguous is therefore the BATCH: `pickRecentFanOut` refuses when more
than one distinct `fan_out_id` survives. Same rule ("a wrong id is worse than
none"), measured on the right thing.

**Status is deliberately not filtered.** `/chat` and `/task` require a
non-terminal row, because a terminal one is evidence the receipt is unnecessary.
By the time a fan-out's gateway gives up, the batch is normally a *mix* — some
subtasks done, some running — so requiring non-terminal rows would drop exactly
the batches furthest along. The recency window is what bounds staleness.

**The polling surface reads rows, not the idempotency snapshot.**
`GET /api/agents/{name}/fan-out/{fan_out_id}` folds `schedule_executions` (where
`fan_out_id` has been stamped on every subtask since FANOUT-001) into an
aggregate. `routers/fan_out.py` does store the whole aggregated response as its
idempotency snapshot, which looks like a free receipt — but `complete()` runs
only once the batch has FINISHED, so the snapshot cannot answer the question a
timed-out caller is actually asking, which is *what is happening right now*.

| aggregate status | means |
|---|---|
| `running` | any subtask can still change — outranks every verdict, because reporting one early is what makes a polling caller stop polling |
| `completed` | every subtask succeeded |
| `partial` | some did. Best-effort is the fan-out's default policy, so this is a normal outcome, not an error |
| `failed` | none did |

`deadline_exceeded` is absent by construction: it is the dispatcher's verdict on
its own outer deadline, held in memory by the call that timed out, and not a
property of any row. Per-task status is the **execution** status verbatim
(`queued`/`running`/`success`/…), not the dispatch response's two-value pair — a
live batch has to distinguish "waiting for a slot" from "running", and a
two-value vocabulary reports a healthy queued subtask as a failure.

**Backend counterparts (#2670):** the in-flight 409 now returns the same
`{error, message, execution_id}` shape `/chat` and `/task` do — it was a bare
string, so `fan_out` could not benefit from the #2661 client that reads that
field — and the batch id is attached to the idempotency claim **when it is
minted** (`FanOutService.execute(on_started=…)`) rather than at `complete()`.
Attaching at the end records the id exactly when nobody needs it any more: the
window in which a concurrent duplicate arrives, and in which this call's own
gateway gives up, is the whole run.

**New MCP tool:** `get_fan_out_result(agent_name, fan_out_id)` — same
`{self} ∪ permitted` gate as `get_execution_result` beside it. A malformed id, an
unknown one and one belonging to another agent are a single uniform 404
(Invariant #8); the id is server-minted and unguessable, so this costs a caller
nothing it could otherwise have had.

Live harness: `src/mcp-server/scripts/verify_914.ts <agent> [chat|task|fanout|all]`.

### Agent-to-Agent Access Control (`src/access.ts` `checkAgentEdge` — ent#628; `chat.ts` `checkAgentAccess` wraps it for the chat family)
```typescript
async function checkAgentAccess(
  client: TrinityClient,
  authContext: McpAuthContext | undefined,
  targetAgentName: string
): Promise<AgentAccessCheckResult> {
  // Access rules for System-scoped keys (Phase 11.1):
  // - ALWAYS allowed - system agent bypasses all permission checks

  // Access rules for User-scoped keys:
  // - Same owner: Always allowed
  // - Shared agent: Allowed
  // - Admin: Always allowed (bypass)
  // - Otherwise: Denied

  // Access rules for Agent-scoped keys (Phase 9.10):
  // - Self: Always allowed
  // - Target in permitted list: Allowed
  // - Otherwise: Denied (even if same owner)
  // - A key row with no agent name: Denied (not promoted to the user rule)

  // Any other scope: Denied — an allowlist, never a fallthrough (#2323)
}
```

Since ent#628 the agent-scope rule has ONE implementation, `src/mcp-server/src/access.ts::checkAgentEdge`, and
every registered tool declares in `TOOL_ACCESS_POLICY` whether it is gated at registration (`enforce`),
gates itself after resolving its target (`in-tool`), is ungated at the MCP layer with a named owner
(`baselined`, naming the backend fence), or has no agent target (`none`); `server.ts` refuses to register a
tool without a row. The backend holds the same line one hop down (trinity-enterprise#629,
`dependencies.agent_may_reach`).

---

## Trinity Client (`src/mcp-server/src/client.ts`)

### Authentication (lines 46-69)
```typescript
async authenticate(username: string, password: string): Promise<void> {
  // Store credentials for re-authentication
  this.username = username;
  this.password = password;

  const formData = new URLSearchParams();
  formData.append("username", username);
  formData.append("password", password);

  const response = await fetch(`${this.baseUrl}/token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: formData,
  });

  // #2322 — parse BEFORE the status check. A login deferred by a second factor
  // answers 403 carrying `mfa_required`; reading only `statusText` would report
  // a bare "Forbidden" for the one failure with an actionable cause.
  const data = (await response.json().catch(() => ({}))) as TokenResponse;

  if (data.mfa_required) {
    throw new Error(
      "Authentication failed: a second factor is required, which this client " +
        "cannot complete. Use a Trinity MCP API key instead of password auth.",
    );
  }
  if (!response.ok) {
    throw new Error(`Authentication failed: ${response.statusText}`);
  }
  // Belt for any 2xx that carries no session — a status code is not proof one
  // was issued, and checking only `response.ok` is what stored `undefined` here.
  if (!data.access_token) {
    throw new Error("Authentication failed: the server returned no access token");
  }

  this.token = data.access_token;
}
```

> **Password auth is the legacy path.** In production `MCP_REQUIRE_API_KEY=true`,
> so the MCP server holds no password and never reaches this method. It stays
> correct because a dev/legacy caller that silently stored `undefined` here is
> exactly the #2322 failure — see [admin-login.md](admin-login.md) for the
> three-status contract.

### Request Pattern with Auto-Retry (lines 103-155)
```typescript
async request<T>(method: string, path: string, body?: unknown, isRetry = false): Promise<T> {
  if (!this.token) {
    throw new Error("Not authenticated. Call authenticate() first or setToken().");
  }

  const response = await fetch(`${this.baseUrl}${path}`, {
    method,
    headers: { Authorization: `Bearer ${this.token}` },
    body: body ? JSON.stringify(body) : undefined,
  });

  // Handle 401 with re-authentication
  if (response.status === 401 && !isRetry) {
    await this.reauthenticate();
    return this.request<T>(method, path, body, true);
  }
}
```

### Chat with Queue Handling (lines 336-378)
```typescript
async chat(name: string, message: string, sourceAgent?: string): Promise<ChatResponse | QueueStatus> {
  // Handle 429 Too Many Requests (agent queue full)
  if (response.status === 429) {
    return {
      error: "Agent is busy",
      queue_status: "queue_full",
      retry_after: details.retry_after || 30,
      agent: name,
    };
  }
}
```

### Parallel Task Execution (`client.task`, lines 511-600)
```typescript
async task(name: string, message: string, options?: TaskOptions, sourceAgent?: string): Promise<ChatResponse> {
  // Stateless execution, no queue, can run N tasks concurrently
  // HTTP ceiling covers platform max per-agent timeout (7200s) + buffer so the
  // client never aborts before the backend resolves per-agent timeout (#418).
  const timeout = options?.async_mode
    ? 30
    : (options?.timeout_seconds ?? 7200) + 60;
  const response = await fetch(`${this.baseUrl}/api/agents/${name}/task`, ...);
}
```

### Fan-Out (`client.fanOut`, lines 621-720)
```typescript
async fanOut(name: string, tasks: FanOutTask[], options?: FanOutOptions): Promise<FanOutResult> {
  // Only include timeout_seconds if caller provided it, so the backend can
  // fall back to the target agent's configured execution_timeout_seconds (#418).
  const body: Record<string, unknown> = {
    tasks,
    agent: options?.agent || "self",
    max_concurrency: options?.max_concurrency || 3,
    policy: options?.policy || "best-effort",
    model: options?.model,
    system_prompt: options?.system_prompt,
    allowed_tools: options?.allowed_tools,
  };
  if (options?.timeout_seconds !== undefined) {
    body.timeout_seconds = options.timeout_seconds;
  }
  // HTTP ceiling matches platform max per-agent timeout (7200s) + buffer.
  const timeout = (options?.timeout_seconds ?? 7200) + 60;
  const response = await fetch(`${this.baseUrl}/api/agents/${name}/fan-out`, ...);
}
```

### Client Factory Pattern (agents.ts:25-38, chat.ts:113-126)
```typescript
const getClient = (authContext?: McpAuthContext): TrinityClient => {
  if (requireApiKey) {
    // MCP API key is REQUIRED - no fallback
    if (!authContext?.mcpApiKey) {
      throw new Error("MCP API key authentication required but no API key found");
    }
    // Create new client instance authenticated with user's MCP API key
    const userClient = new TrinityClient(client.getBaseUrl());
    userClient.setToken(authContext.mcpApiKey);
    return userClient;
  }
  // API key auth disabled - use base client (backward compatibility for local dev)
  return client;
};
```

**Key Change (2025-12-03)**: When `requireApiKey=true`, the MCP server no longer falls back to an admin-authenticated client. All API calls MUST include the user's MCP API key. This eliminates the need for admin username/password credentials between MCP server and backend.

---

## Backend Layer

### MCP API Key Validation (`routers/mcp_keys.py:144-180`)
```python
@router.post("/validate")
async def validate_mcp_api_key_http_endpoint(request: Request):
    """
    Validate an MCP API key (called by the MCP server).
    NOT protected by JWT - validates MCP API keys.
    """
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(401, "Missing or invalid Authorization header")

    api_key = auth_header[7:]  # Remove "Bearer " prefix
    result = db.validate_mcp_api_key(api_key)

    if not result:
        raise HTTPException(status_code=401, detail="Invalid or inactive API key")

    return {
        "valid": True,
        "user_id": result.get("user_id"),
        "user_email": result.get("user_email"),
        "key_name": result.get("key_name"),
        "agent_name": result.get("agent_name"),  # For agent-to-agent
        "scope": result.get("scope", "user"),  # 'user' or 'agent'
        "user_role": result.get("user_role", "user"),  # The key OWNER's role, on every scope (#4654)
    }
```

### MCP API Key Management (`routers/mcp_keys.py`)

| Line | Endpoint | Method | Purpose |
|------|----------|--------|---------|
| 14-34 | `/api/mcp/keys` | POST | Create API key |
| 37-51 | `/api/mcp/keys` | GET | List user's keys |
| 54-96 | `/api/mcp/keys/ensure-default` | POST | Ensure default key exists |
| 99-111 | `/api/mcp/keys/{id}` | GET | Get key details |
| 114-126 | `/api/mcp/keys/{id}/revoke` | POST | Revoke key |
| 129-141 | `/api/mcp/keys/{id}` | DELETE | Delete key |
| 144-180 | `/api/mcp/validate` | POST | Validate API key (MCP server) |

---

## Database Layer (`src/backend/database.py`)

### MCP API Keys Table (lines 356-371)
```sql
CREATE TABLE IF NOT EXISTS mcp_api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    key_prefix TEXT NOT NULL,
    key_hash TEXT UNIQUE NOT NULL,  -- SHA-256 hash
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    usage_count INTEGER DEFAULT 0,
    is_active INTEGER DEFAULT 1,
    user_id INTEGER NOT NULL,
    agent_name TEXT,  -- For agent-scoped keys
    scope TEXT DEFAULT 'user',  -- 'user', 'agent', or 'system'
    FOREIGN KEY (user_id) REFERENCES users(id)
);
```

### Key Operations
| Method | Purpose |
|--------|---------|
| `create_mcp_api_key()` | Generate and store key with SHA-256 hash |
| `validate_mcp_api_key()` | Validate key, update usage count and last_used_at |
| `list_mcp_api_keys()` | List user's keys (without secrets) |
| `revoke_mcp_api_key()` | Deactivate key (set is_active=0) |
| `delete_mcp_api_key()` | Permanently delete key |

### Key Format
```python
def _generate_mcp_api_key(self) -> str:
    return f"trinity_mcp_{secrets.token_urlsafe(32)}"
```

---

## Frontend Layer (API Key Management)

### ApiKeys.vue (`src/frontend/src/views/ApiKeys.vue`)

```javascript
// List keys
const fetchApiKeys = async () => {
  const response = await fetch('/api/mcp/keys', {
    headers: { 'Authorization': `Bearer ${authStore.token}` }
  })
  apiKeys.value = await response.json()
}

// Create key (shown only once!)
const createKey = async () => {
  const response = await fetch('/api/mcp/keys', {
    method: 'POST',
    body: JSON.stringify({ name: newKey.value.name })
  })
  createdApiKey.value = data.api_key  // Display full key once
}
```

---

## Docker Configuration

### Local (`docker-compose.yml:94-113`)
```yaml
mcp-server:
  ports:
    - "8080:8080"
  environment:
    - TRINITY_API_URL=http://backend:8000
    - MCP_REQUIRE_API_KEY=${MCP_REQUIRE_API_KEY:-false}
    # Note: TRINITY_USERNAME/PASSWORD only needed when MCP_REQUIRE_API_KEY=false
```

### Production (`docker-compose.prod.yml:141-165`)
```yaml
mcp-server:
  ports:
    - "8007:8080"  # External port 8007
  environment:
    - MCP_REQUIRE_API_KEY=${MCP_REQUIRE_API_KEY:-true}
    # No admin credentials needed - uses user's MCP API key for all backend calls
```

**Important**: In production (`MCP_REQUIRE_API_KEY=true`), the MCP server does NOT need `TRINITY_USERNAME` or `TRINITY_PASSWORD`. All backend API calls are authenticated using the user's MCP API key from each request.

---

## Client Configuration

### Claude Code `.mcp.json`
```json
{
  "mcpServers": {
    "trinity": {
      "type": "http",
      "url": "http://localhost:8080/mcp",
      "headers": {
        "Authorization": "Bearer trinity_mcp_YOUR_API_KEY"
      }
    }
  }
}
```

---

## Side Effects

### Usage Tracking
Every API key validation increments usage counter:
```python
cursor.execute("""
    UPDATE mcp_api_keys
    SET last_used_at = ?, usage_count = usage_count + 1
    WHERE id = ?
""", (now, row["id"]))
```

### Audit Logging
```python
await log_audit_event(
    event_type="mcp_api_key",
    action="create|validate|revoke|delete",
    user_id=current_user.username,
    resource=f"mcp_key-{key_id}",
    ip_address=request.client.host
)
```

### Dashboard Timeline Visualization
MCP executions appear on the Dashboard Timeline with distinct **pink** color (`#ec4899`) when `triggered_by='mcp'`. This distinguishes MCP-initiated tasks from manual (green), scheduled (purple), and agent-triggered (cyan) executions. See [Dashboard Timeline View](dashboard-timeline-view.md) for full color scheme.

---

## Error Handling

| Error Case | HTTP Status | Source |
|------------|-------------|--------|
| Missing Authorization | 401 | MCP Server |
| Invalid API key | 401 | Backend validation |
| Agent not found | 404 | Backend |
| Chat timeout | 503 | Backend (120s) |
| Access denied (agent-to-agent) | 403 | MCP Chat Tool |

---

## Security Considerations

1. **API Key Hashing**: SHA-256, never stored in plaintext
2. **One-time Display**: Full key only shown at creation
3. **Key Prefix Tracking**: Only `trinity_mcp_XXXX...` shown in UI
4. **Usage Audit**: All usage tracked with timestamps and IP
5. **Token Refresh**: Auto-refresh on 401 in Trinity client
6. **Network Isolation**: Agent chat via internal Docker network
7. **Agent-to-Agent Access Control**: Validates ownership/sharing before allowing communication
8. **Request-Scoped Auth**: No shared state between concurrent requests (race condition fixed)

---

## Troubleshooting

### Race Condition Bug (Fixed 2025-12-02)

**Symptoms**:
- Agents created via MCP assigned to wrong user (usually 'admin' or last authenticated user)
- Multiple concurrent MCP requests interfere with each other

**Root Cause**:
- Module-level `currentAuthContext` variable shared across all requests
- Request A sets context, Request B overwrites it, Request A reads wrong context

**Fix**:
- Removed module-level state
- Use FastMCP's `context.session` for request-scoped auth context
- Each request gets its own isolated auth context
- No race conditions possible

**Validation**:
```bash
# Create agents from two different users simultaneously
# Both agents should be owned by their respective creators, not admin
```

### Backend Validation Bug (Fixed 2025-12-02)

**Symptoms**:
- MCP API keys always fail validation
- Backend logs show "MCP validation result: {...}" but auth still fails

**Root Cause**:
```python
# ❌ BEFORE (BROKEN)
if mcp_key_info.get("valid"):  # Dict doesn't have "valid" key!
    # This block never executes

# ✅ AFTER (FIXED)
if mcp_key_info:  # validate_mcp_api_key() returns dict if valid, None if invalid
    # This correctly checks if key is valid
```

**Fix Location**: `src/backend/dependencies.py:139`

---

## Testing

### Manual Testing
```bash
# Create API key
curl -X POST http://localhost:8000/api/mcp/keys \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "my-orchestrator-key", "description": "For head agent"}'

# List keys
curl http://localhost:8000/api/mcp/keys \
  -H "Authorization: Bearer $TOKEN"

# Validate key (MCP server calls this)
curl -X POST http://localhost:8000/api/mcp/validate \
  -H "Authorization: Bearer trinity_mcp_YOUR_KEY"

# Test MCP tool via Claude Code
# In Claude Code with .mcp.json configured:
# "List all Trinity agents"
# "Create an agent named test-agent"
# "Chat with test-agent and ask it to list files"
```

### Integration Testing
```bash
# Start MCP server
cd src/mcp-server
npm run build
npm start

# Test with MCP inspector
npx @modelcontextprotocol/inspector http://localhost:8080/mcp

# Verify 44 tools are registered:
# Agent tools (16):
# - list_agents, get_agent, get_agent_info, create_agent, delete_agent
# - start_agent, stop_agent, list_templates
# - get_credential_status, inject_credentials, export_credentials
# - import_credentials, get_credential_encryption_key
#   (with a key, import_credentials is not listed: it takes a signed-in session)
# - get_agent_ssh_access, deploy_local_agent, initialize_github_sync
# Chat tools (3):
# - chat_with_agent, get_chat_history, get_agent_logs
# System tools (6):
# - deploy_system, list_systems, restart_system, get_system_manifest
# - teardown_system (ent#454 — proxies an entitlement-gated route, license-blind)
# - apply_system (ent#695 — reconciles a live instance to a manifest; human-only)
# Docs tools (1):
# - get_agent_requirements
# Skills tools (7):
# - list_skills, get_skill, get_skills_library_status
# - assign_skill_to_agent, set_agent_skills, sync_agent_skills, get_agent_skills
# Schedule tools (8):
# - list_agent_schedules, create_agent_schedule, get_agent_schedule
# - update_agent_schedule, delete_agent_schedule, toggle_agent_schedule
# - trigger_agent_schedule, get_schedule_executions
# Tag tools (5) - ORG-001 Phase 3:
# - list_tags, get_agent_tags, tag_agent, untag_agent, set_agent_tags
```

### Race Condition Testing
```bash
# Test concurrent agent creation from different users
# All agents should be owned by their respective creators

# Terminal 1 (user1)
USER1_KEY="trinity_mcp_user1_key"
claude --mcp-key "$USER1_KEY" "Create an agent named user1-agent"

# Terminal 2 (user2) - run simultaneously
USER2_KEY="trinity_mcp_user2_key"
claude --mcp-key "$USER2_KEY" "Create an agent named user2-agent"

# Verify ownership
curl http://localhost:8000/api/agents/user1-agent | jq .owner  # Should be user1
curl http://localhost:8000/api/agents/user2-agent | jq .owner  # Should be user2
```

---

## Revision History

| Date | Changes |
|------|---------|
| 2026-04-20 | **Inter-agent timeout fix (#418)**: Removed Zod `.default(600)` from `timeout_seconds` on `chat_with_agent` (`parallel=true`) and `fan_out` in `src/mcp-server/src/tools/chat.ts`. When omitted, backend now falls back to the target agent's configured `execution_timeout_seconds` (TIMEOUT-001; default 900s, max 7200s). `client.ts` HTTP fetch ceilings in `task()` and `fanOut()` raised from `(timeout \|\| 600) + 10` to `(timeout ?? 7200) + 60` so the client never aborts before the backend. `fanOut()` now conditionally spreads `timeout_seconds` so the backend sees `None` and triggers per-agent fallback. |
| 2026-02-22 | **Subscription tools (SUB-001)**: Tool count updated from 45 to 51. Added 6 subscription management tools: `register_subscription`, `list_subscriptions`, `assign_subscription`, `clear_agent_subscription`, `get_agent_auth`, `delete_subscription`. See [subscription-management.md](subscription-management.md) for full documentation. |
| 2026-02-20 | **Notification tools (NOTIF-001)**: Tool count updated from 44 to 45. Added `send_notification` tool. |
| 2026-02-20 | **Schedule tools: Per-schedule execution config**: `create_agent_schedule` and `update_agent_schedule` now support `timeout_seconds` and `allowed_tools` parameters for per-schedule execution configuration. Added dedicated Schedule Tools section with parameter table. |
| 2026-02-17 | **Tag tools (ORG-001 Phase 3)**: Tool count updated from 39 to 44. Added 5 tag management tools: `list_tags`, `get_agent_tags`, `tag_agent`, `untag_agent`, `set_agent_tags`. See [agent-tags.md](agent-tags.md) for full documentation. |
| 2026-02-13 | **SSH host detection fix (cross-ref)**: The `get_agent_ssh_access` tool now returns correct host in production deployments. See [ssh-access.md](ssh-access.md) for details on the `FRONTEND_URL` domain extraction fix. |
| 2026-02-05 | **CRED-002 Credential System**: Tool count updated from 36 to 39 (16 agent, 3 chat, 4 system, 1 docs, 7 skills, 8 schedule). Replaced `reload_credentials` with 4 new credential tools: `inject_credentials`, `export_credentials`, `import_credentials`, `get_credential_encryption_key`. Updated all line numbers for agents.ts. |
| 2026-01-30 | **Async mode (fire-and-forget)**: Added `async` parameter to `chat_with_agent` tool. When `parallel=true` and `async=true`, returns immediately with `execution_id` for polling. Backend spawns background task via `asyncio.create_task()`. Poll `GET /api/agents/{name}/executions/{id}` for results. |
| 2026-01-29 | **Schedule tools (MCP-SCHED-001)**: Added 8 schedule management tools - list_agent_schedules, create_agent_schedule, get_agent_schedule, update_agent_schedule, delete_agent_schedule, toggle_agent_schedule, trigger_agent_schedule, get_schedule_executions. Total now 36 tools (13 agent, 3 chat, 4 system, 1 docs, 7 skills, 8 schedule). |
| 2026-01-23 | **Flow verification**: Updated all line numbers to match current implementation. Verified 21 tools (13 agent, 3 chat, 4 system, 1 docs). Updated client.ts line refs (authenticate: 46-69, request: 103-155, chat: 336-378, task: 393-445). Updated dependencies.py refs (104-155). Updated mcp_keys.py refs (144-180). Added ensure-default endpoint. Fixed database table line (356-371). |
| 2026-01-15 | **Docs**: Added Dashboard Timeline Visualization section noting pink (#ec4899) color for MCP executions |
| 2026-01-03 | **get_agent_info tool**: Added new tool to retrieve full template.yaml metadata for agents. Supports access control - agent-scoped keys can only access self + permitted agents. Returns capabilities, commands, MCP servers, tools, skills, use cases. |
| 2026-01-03 | **Tool count update**: 21 tools total (13 agent, 3 chat, 4 system, 1 docs). Added `get_agent_info` (agents.ts:103-145) and `get_agent_ssh_access` (agents.ts:385-420). Updated all line numbers. |
| 2025-12-30 | **Agent-to-agent chat tracking**: Non-parallel `chat_with_agent` calls now create `schedule_executions` records when agent-scoped, ensuring all MCP agent communications appear in Tasks tab. |
| 2025-12-30 | **Dynamic GitHub Templates**: `create_agent` now supports any `github:owner/repo` format - not just pre-defined templates. Uses system GITHUB_PAT for access. |
| 2025-12-22 | Added parallel mode to chat_with_agent tool |
| 2025-12-03 | MCP API key authentication deployed to production |
| 2025-12-02 | Fixed race condition bug in auth context handling |

---

## Status
Working - All 51 MCP tools functional with API key authentication, agent-to-agent access control, system agent bypass, CRED-002 credential system, SUB-001 subscription management, tag management (ORG-001), NOTIF-001 notifications, and race condition fixed

---

## Related Flows

- **Upstream**: Auth0 Authentication (user creates keys)
- **Integrates With**:
  - Execution Queue (`execution-queue.md`) - `chat_with_agent` calls go through queue with 429 handling (unless `parallel: true`)
  - Parallel Headless Execution (`parallel-headless-execution.md`) - When `parallel: true`, bypasses queue and uses `/task` endpoint (Added 2025-12-22)
  - Agent Permissions (`agent-permissions.md`) - Agent-scoped keys use permission system (Phase 9.10)
  - SSH Access (`ssh-access.md`) - `get_agent_ssh_access` tool implementation with host detection priority
- **Downstream**: Agent Lifecycle, Agent Chat, Credential Injection, Agent Sharing (access control)
