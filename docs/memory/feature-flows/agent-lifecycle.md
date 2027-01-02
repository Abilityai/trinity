# Feature: Agent Lifecycle

> **Updated**: 2026-03-26 - **Line number refresh and Trinity injection cleanup**: Updated all line numbers to match current code. Removed all references to `inject_trinity_meta_prompt()` (deleted in Issue #136). Added bulk endpoints (context-stats, execution-stats, autonomy-status, slots), queue endpoints, and activity stream endpoints. Updated delete flow for EVT-001 event subscriptions and AVATAR-002 emotion images.
>
> **Previous (2026-03-15)**: **Issue #136: Runtime platform prompt injection**: Removed `inject_trinity_meta_prompt()` from startup sequence. Platform instructions are now injected at runtime via `--append-system-prompt` on every chat/task request (see `system-wide-trinity-prompt.md`). Startup injection order reduced to: Credentials → Skills → Read-Only Hooks.

## Overview
Complete lifecycle management for Trinity agents: create, start, stop, and delete Docker containers with credential injection (CRED-002), skill injection, read-only hooks, network isolation, and WebSocket broadcasts. Includes bulk stats/status endpoints, queue management, and activity streams.

## User Story
As a Trinity platform user, I want to create, start, stop, and delete agents so that I can manage isolated Claude Code execution environments with custom configurations, credentials, and skills.

---

## Entry Points

### Create Agent
- **UI**: `src/frontend/src/views/Dashboard.vue` - chassis-header "Create Agent" button (all dashboard modes; the Agents page was retired into the Dashboard List mode in trinity-enterprise#260)
- **API**: `POST /api/agents`

### Start/Stop Agent (Toggle)
- **UI**: Unified toggle control across all pages (all use `size="sm"` as of 2026-02-18):
  - `src/frontend/src/components/AgentHeader.vue:38-43` - Detail page header
  - `src/frontend/src/components/AgentListPanel.vue` - Dashboard List rows (hidden on system rows — grid-tile guard; ent#260)
  - `src/frontend/src/components/AgentTile.vue` - Dashboard Grid tiles
- **Component**: `src/frontend/src/components/RunningStateToggle.vue` - Reusable toggle (default size changed from 'md' to 'sm')
- **API**: `POST /api/agents/{agent_name}/start` or `POST /api/agents/{agent_name}/stop`

### Delete Agent
- **UI**: `src/frontend/src/views/AgentDetail.vue:137-146` - Delete button (trash icon)
- **API**: `DELETE /api/agents/{agent_name}`

### Rename Agent (RENAME-001)
- **UI**: `src/frontend/src/components/AgentHeader.vue` - Pencil icon next to agent name (visible for owners/admins, not system agents)
- **API**: `PUT /api/agents/{agent_name}/rename`
- **MCP**: `rename_agent` tool with `name` and `new_name` parameters

---

## Frontend Layer

### Components

**Running State Toggle** - `src/frontend/src/components/RunningStateToggle.vue` (NEW 2026-01-26)
- Unified toggle component replacing separate Start/Stop buttons
- Props: `modelValue` (boolean), `loading`, `disabled`, `showLabel`, `size` (sm/md/lg, default: 'sm' as of 2026-02-18)
- Events: `update:modelValue`, `toggle`
- Shows "Running" (green) or "Stopped" (gray) state
- Loading spinner overlay during API calls
- **2026-02-18**: Default size changed from 'md' to 'sm' for consistency across all toggle locations

**Dashboard List View** - `src/frontend/src/components/AgentListPanel.vue` (ent#260 — replaces the retired `views/Agents.vue`)
- Create Agent button lives in the Dashboard chassis header (opens `CreateAgentModal`)
- RunningStateToggle per row, rewired to `networkStore.toggleAgentRunning` (+ `isTogglingRunning` loading map; result-object toasts)

**Agent Detail View** - `src/frontend/src/views/AgentDetail.vue`
- Lines 28-59: AgentHeader with `@toggle="toggleRunning"` event
- Line 275: Default tab is now 'tasks' (changed from 'info' in UI-001)
- Lines 425-434: `toggleRunning()` function (calls start or stop based on status)
- Lines 44-49: Delete button passed to AgentHeader (conditional on `agent.can_delete`)
- Lifecycle methods via composable (see below)

**Agent Header** - `src/frontend/src/components/AgentHeader.vue`
- **Layout (UI-001)**: 3-row structure - Row 1 (Identity + Actions), Row 2 (Settings + Stats), Row 3 (Git)
- Lines 38-43: RunningStateToggle (size: sm) in Row 1 (changed from lg to sm on 2026-02-18)
- Lines 65-70: AutonomyToggle (size: sm) in Row 2 (changed from md to sm on 2026-02-18)
- Lines 74-79: ReadOnlyToggle (size: sm) in Row 2 (changed from md to sm on 2026-02-18)
- **TOKEN USAGE ROW** (2026-05-03, #250): 4th row between stats and git; shows 7-day SparklineChart (amber, 56×16), today's cost, trend vs 7-day avg (warning/success/gray), lifetime totals. `v-if="tokenStats && tokenStats.lifetime_executions > 0"` — hidden for new agents. Prop: `:token-stats` from AgentDetail.vue.
- Emits `toggle` event instead of separate `start`/`stop`

**Agent Node (Dashboard)** - `src/frontend/src/components/AgentNode.vue`
- Lines 57-65: RunningStateToggle (size: sm, nodrag class)
- Lines 376-385: `handleRunningToggle()` function

**Agent Lifecycle Composable** - `src/frontend/src/composables/useAgentLifecycle.js`
- Line 19-31: `startAgent()` function
- Line 33-45: `stopAgent()` function
- Line 47-62: `deleteAgent()` function with confirmation dialog

**Create Agent Modal** - `src/frontend/src/components/CreateAgentModal.vue`
- Line 9: Form submit calls `createAgent()`
- Agent identifier input previews the formatted name before submission (#3463), matching `utils/helpers.py::sanitize_agent_name`: ASCII letters/numbers plus dots, underscores and hyphens, leading non-alphanumeric characters removed, repeated hyphens collapsed, trailing hyphens removed, then lowercase. The raw input still goes to the API. Names that format to empty are blocked with an example next to the field; there is no client-side length cap.
- Line 26-137: Template selection (blank, GitHub, local)
- Name prefill from the source (trinity-enterprise#964): `sourceName` is the repository's own name without the owner for **Import a GitHub repository** (any accepted form, any import intent, via `parseGithubRepo`), or a GitHub template's `agent_name` (its template.yaml `name:`, surfaced by `template_service._build_template`), else that template's repo name. Blank and local templates carry none. A `watch` writes it into Name only while Name is empty or still equals the previous prefill, so a hand-typed Name survives a source change; `idOverride` is never touched. A candidate that sanitizes to nothing leaves Name empty. The create payload is unchanged.
- Lines 191-196: `initialTemplate` prop - Pre-selects template when modal opens
- Line 198: `emit('created', agent)` - Emits created agent for navigation
- Lines 207-210: Watch for `initialTemplate` prop changes
- Lines 263-285: `createAgent()` method - emits `created` event on success

### State Management (`src/frontend/src/stores/agents.js`)

```javascript
// Line 90-107: Create agent
async createAgent(config) {
  const response = await axios.post('/api/agents', config, {
    headers: authStore.authHeader
  })
  // Don't push here - WebSocket 'agent_created' event handles adding to list
  return response.data
}

// Line 109-124: Delete agent
async deleteAgent(name) {
  await axios.delete(`/api/agents/${name}`, {
    headers: authStore.authHeader
  })
  this.agents = this.agents.filter(agent => agent.name !== name)
}

// Line 126-140: Start agent
async startAgent(name) {
  const response = await axios.post(`/api/agents/${name}/start`, {}, {
    headers: authStore.authHeader
  })
  const agent = this.agents.find(a => a.name === name)
  if (agent) agent.status = 'running'
  return { success: true, message: response.data?.message || `Agent ${name} started` }
}

// Line 142-156: Stop agent
async stopAgent(name) {
  const response = await axios.post(`/api/agents/${name}/stop`, {}, {
    headers: authStore.authHeader
  })
  const agent = this.agents.find(a => a.name === name)
  if (agent) agent.status = 'stopped'
  return { success: true, message: response.data?.message || `Agent ${name} stopped` }
}

// Line 183-218: Toggle agent running state (NEW 2026-01-26)
async toggleAgentRunning(name) {
  const agent = this.agents.find(a => a.name === name)
  if (!agent) return { success: false, error: 'Agent not found' }

  this.runningToggleLoading[name] = true  // Track loading per agent

  try {
    if (agent.status === 'running') {
      await axios.post(`/api/agents/${name}/stop`, {}, { headers: authStore.authHeader })
      agent.status = 'stopped'
    } else {
      await axios.post(`/api/agents/${name}/start`, {}, { headers: authStore.authHeader })
      agent.status = 'running'
    }
    return { success: true, status: agent.status }
  } catch (error) {
    return { success: false, error: error.response?.data?.detail || 'Failed to toggle agent' }
  } finally {
    this.runningToggleLoading[name] = false
  }
}
```

---

## Backend Layer

### Architecture (Post-Refactoring)

The agent router uses a **thin router + service layer** architecture:

| Layer | File | Purpose |
|-------|------|---------|
| Router | `src/backend/routers/agents.py` (647 lines) | Core CRUD, lifecycle, stats, queue, activities, terminal |
| Router | `src/backend/routers/agent_config.py` | Per-agent settings (autonomy, read-only, resources, capabilities, capacity, timeout, api-key) |
| Router | `src/backend/routers/agent_files.py` | Files, info, playbooks, permissions, metrics, folders |
| Router | `src/backend/routers/agent_rename.py` | Rename endpoint |
| Router | `src/backend/routers/agent_ssh.py` | SSH access endpoint |
| Services | `src/backend/services/agent_service/` | Business logic modules |

**Service Modules:**

| Module | Lines | Key Functions |
|--------|-------|---------------|
| `helpers.py` | 467 | `validate_base_image()` (:35), `get_accessible_agents()` (:131, uses batch query), `get_next_version_name()` (:264), `check_shared_folder_mounts_match()` (:324), `check_api_key_env_matches()` (:367, SUB-002 three-way check), `check_resource_limits_match()` (:408), `check_full_capabilities_match()` (:441) |
| `lifecycle.py` | 403 | `inject_assigned_credentials()` (:68), `inject_assigned_skills()` (:127), `start_agent_internal()` (:168), `recreate_container_with_updated_config()` (:243, SUB-002: manages `CLAUDE_CODE_OAUTH_TOKEN` and `ANTHROPIC_API_KEY` env vars) |
| `crud.py` | 552 | `get_platform_version()` (:40), `create_agent_internal()` (:52) |
| `terminal.py` | 320 | `TerminalSessionManager` class |

**Shared Services:**

| Module | Lines | Key Functions |
|--------|-------|---------------|
| `services/settings_service.py` | 124 | `get_anthropic_api_key()`, `get_github_pat()`, `get_ops_setting()` |
| `services/agent_client.py` | 379 | `AgentClient.chat()`, `AgentClient.get_session()` |

### Pydantic Models (`src/backend/models.py:10-40`)

```python
class AgentConfig(BaseModel):
    name: str
    # (#2104: the free-text `type` taxonomy is retired — a legacy `type=` kwarg
    # is silently ignored; tags classify agents)
    base_image: str = "trinity-agent-base:latest"
    resources: Optional[dict] = {"cpu": "2", "memory": "4g"}
    tools: Optional[List[str]] = ["filesystem", "web_search"]
    mcp_servers: Optional[List[str]] = []
    custom_instructions: Optional[str] = None
    port: Optional[int] = None  # SSH port (auto-assigned)
    template: Optional[str] = None
    github_repo: Optional[str] = None  # GitHub-native agent support
    github_credential_id: Optional[str] = None

class AgentStatus(BaseModel):
    name: str
    type: str
    status: str  # "running" | "stopped"
    port: int    # SSH port only
    created: datetime
    resources: dict
    container_id: Optional[str] = None
    template: Optional[str] = None
```

**Response Enrichment** (`src/backend/routers/agents.py:291-296` - AVATAR-001):
The `GET /api/agents/{agent_name}` response dict is enriched with `avatar_url`:
```python
# Avatar URL (AVATAR-001)
identity = db.get_avatar_identity(agent_name)
if identity and identity.get("updated_at"):
    agent_dict["avatar_url"] = f"/api/agents/{agent_name}/avatar?v={identity['updated_at']}"
else:
    agent_dict["avatar_url"] = None
```

### Endpoints

#### Create Agent (`src/backend/routers/agents.py:307-310`)
```python
@router.post("")
async def create_agent_endpoint(config: AgentConfig, request: Request, current_user: User = Depends(get_current_user)):
    """Create a new agent."""
    return await create_agent_internal(config, current_user, request, skip_name_sanitization=False)
```

**Service Function** (`src/backend/services/agent_service/crud.py`):

> **#1484 phase-helper layout**: `create_agent_internal` is now a **thin orchestrator over fenced private phase-helpers** (CC-trivial gates + the `if docker_client: try/except/else` stay inline; each fat phase — ephemeral pre-gate, template/fork resolution, config staging, env build, volume mounts, `_create_agent_container`, register, materialize — is a `_*` helper returning into the orchestrator's locals). The except/else read a single `_RollbackHandles` dataclass. The numbered "Business Logic" steps below still describe the same behavior (byte-identical decomposition) but their inline line numbers are stale — the canonical structure lives in `architecture.md` (Services → `agent_service/crud.py`). Behavior is pinned by `tests/unit/test_1484_create_agent_characterization.py`.

**Imports** (lines 1-32):
```python
from services.settings_service import get_anthropic_api_key  # Line 29 - centralized settings
```

**Business Logic:**
1. **Sanitize name** (line 78-82): Lowercase, replace special chars with hyphens via `sanitize_agent_name()`
2. **Check existence** (line 87-88): Query Docker via `get_agent_by_name()` AND database via `db.get_agent_owner()`. Returns HTTP 409 if duplicate found.
3. **Validate base image** (line 91): `validate_base_image(config.base_image)` checks against allowlist (SEC-172). Returns HTTP 403 if image not allowed.
4. **Load template** (line 97-179): GitHub or local template processing, extract shared folder config
4. **Auto-assign port**: Find next available SSH port via `get_next_available_port()`. **#2215:** the call now sits INSIDE the docker try-block immediately before the container run (inside the rollback fence — the allocator fails loud on a Docker listing fault, and a raise before the try would strand the `agent_git_config` working-branch reservation the template-resolution step already wrote for `github:` templates), and the returned port carries a transient Redis reservation (`port_alloc:{port}`, SETNX + 600s TTL) so two concurrent creations cannot be handed the same port; a bind conflict at `containers.run` is retried up to 3× with the failed ports excluded (`_run_agent_container_with_port_retry`)
5. **Generate credential files** (line 188-200): Create empty template structure (CRED-002: no longer auto-injects credentials)
6. **Create MCP API key** (line 260-271): Generate agent-scoped Trinity MCP access key
7. **Build env vars** (line 273-344): `ANTHROPIC_API_KEY` via `get_anthropic_api_key()`, GitHub repo/PAT
8. **Create persistent volume** (line 348-360): Per-agent workspace volume for Pillar III compliance
9. **Mount Trinity meta-prompt** (line 374-379): Mount `/trinity-meta-prompt` volume for planning commands
10. **Create container** (line 428-454): Docker SDK `containers.run()` with security options
11. **Register ownership** (line 472): `db.register_agent_owner(current_user.username)`
12. **Grant default permissions** (line 475-480): Same-owner agent permissions (Phase 9.10)
13. **Upsert shared folder config** (line 394-404): Persist config from template BEFORE container creation
14. **Create git config** (line 483-496): For GitHub-native agents (Phase 7)
15. **Broadcast WebSocket** (line 458-470): `agent_created` event
16. **Audit log**: Handled by router after service call

> **CRED-002 (2026-02-05)**: Credentials are NO LONGER auto-injected during agent creation.
> They are added after creation via:
> - Quick Inject (paste .env text in Credentials tab)
> - Import from `.credentials.enc` on startup
> - `POST /api/agents/{name}/credentials/inject` as a person: a signed-in session or the owner's own user-scoped key, which is how the `inject_credentials` MCP tool reaches it (agent and system keys are refused)
>
> **Bug Fix (2026-02-05)**: Removed orphaned credential injection loop (lines 312-332 in crud.py) that referenced undefined `agent_credentials` variable. This dead code was left behind during the CRED-002 refactor but never executed since the variable was already removed.

#### Delete Agent (`src/backend/routers/agents.py:328-435`)
```python
@router.delete("/{agent_name}")
async def delete_agent_endpoint(agent_name: str, request: Request, current_user: User = Depends(get_current_user)):
    # System agent protection check (line 332-336)
    if db.is_system_agent(agent_name):
        raise HTTPException(403, "System agents cannot be deleted")

    # Authorization check: owner or admin (line 338-339)
    if not db.can_user_delete_agent(current_user.username, agent_name):
        raise HTTPException(403, "Permission denied")

    container = get_agent_container(agent_name)
    await container_stop(container)
    await container_remove(container)

    # Delete persistent volume (line 351-359)
    volume = await volume_get(f"agent-{agent_name}-workspace")
    await volume_remove(volume)

    # Delete schedules (line 363)
    # Delete git config (line 366)
    # Delete MCP API key (line 369-372)
    # Delete agent permissions (line 375-378)
    # Delete agent event subscriptions - EVT-001 (line 381-384)
    # Delete agent skills (line 387-390)
    # Delete shared folder config + shared volume (line 393-402)
    # Delete agent tags - ORG-001 (line 405-408)
    # Delete cached avatar, reference, and emotion images - AVATAR-001/002 (line 410-425):
    #   Deletes {name}.webp, {name}.png, {name}_ref.png,
    #   and {name}_emotion_{emotion}.webp/.png for all AVATAR_EMOTIONS
    # Delete ownership (line 427) - cascades to shares
    # Broadcast WebSocket (line 429-433), return response (line 435)
```

#### Rename Agent (RENAME-001) (`src/backend/routers/agent_rename.py`)
```python
@router.put("/{agent_name}/rename")
async def rename_agent_endpoint(agent_name: str, body: RenameAgentRequest, ...):
    """
    Rename an agent. System agents cannot be renamed.

    1. Check permission (owner or admin, not system agent)
    2. Validate and sanitize new name (Docker-compatible)
    3. Stop container if running
    4. Rename Docker container (container.rename())
    5. Update all 17 database tables atomically (db.rename_agent())
    6. Rename cached avatar, reference, and emotion files (AVATAR-001/002, agent_rename.py:138-157):
       Renames {name}.webp, {name}.png, {name}_ref.png, and emotion variants
    7. Broadcast WebSocket 'agent_renamed' event
    8. Return {message, old_name, new_name, was_running}
    """
```

**Database Method** (`src/backend/db/agent_settings/metadata.py:58`):
```python
def rename_agent(self, old_name: str, new_name: str) -> bool:
    """
    Atomically update agent_name in all tables:
    - agent_ownership (primary)
    - agent_sharing, agent_schedules, schedule_executions
    - chat_sessions, chat_messages, agent_activities
    - agent_permissions (source AND target)
    - agent_shared_folder_config, agent_git_config
    - agent_skills, agent_tags, agent_public_links
    - mcp_api_keys, agent_health_checks, agent_dashboard_values
    - monitoring_alert_cooldowns
    """
```

**MCP Tool** (`src/mcp-server/src/tools/agents.ts:260-295`):
```typescript
renameAgent: {
  name: "rename_agent",
  canAccess: humanOnlyToolAccess("person"),  // listed to user keys only (trinity-enterprise#719)
  parameters: z.object({
    name: z.string().describe("Current agent name"),
    new_name: z.string().describe("New agent name"),
  }),
  execute: async ({ name, new_name }) => {
    return apiClient.renameAgent(name, new_name);
  }
}
```

**Frontend** (`src/frontend/src/components/AgentHeader.vue:8-30`):
- Pencil icon button next to agent name (visible when `agent.can_share && !agent.is_system`)
- Inline editing with input field, Enter to save, Escape to cancel
- Emits `rename` event handled by `AgentDetail.vue:renameAgent()`
- On success, navigates to new URL `/agents/{new_name}`

#### Start Agent (`src/backend/routers/agents.py:442-470`)
```python
@router.post("/{agent_name}/start")
async def start_agent_endpoint(agent_name: AuthorizedAgentByName, request: Request, current_user: CurrentUser):
    """
    Start an agent.

    Note: Uses AuthorizedAgentByName dependency which checks user has access to agent
    (owner, shared user, or admin). This prevents unauthorized users from starting
    agents they don't own.
    """
    result = await start_agent_internal(agent_name)
    credentials_status = result.get("credentials_injection", "unknown")

    # Broadcast WebSocket (both main + filtered/Trinity Connect)
    # Return start result with credentials injection status
```

**Service Function** (`src/backend/services/agent_service/lifecycle.py:168-240`):

**Imports** (lines 1-25):
```python
from services.settings_service import get_anthropic_api_key, get_agent_full_capabilities  # Line 22
from services.skill_service import skill_service             # Line 23 - skill injection
from .helpers import check_shared_folder_mounts_match, check_api_key_env_matches, check_resource_limits_match, check_full_capabilities_match  # Line 24
from .read_only import inject_read_only_hooks                # Line 25 - read-only mode
```

```python
async def start_agent_internal(agent_name: str) -> dict:
    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Check if container needs recreation for shared folders, API key/token, resources, or capabilities
    # NOTE: check_api_key_env_matches() performs a three-way check (SUB-002):
    #   - Subscription assigned: must have CLAUDE_CODE_OAUTH_TOKEN, must NOT have ANTHROPIC_API_KEY
    #   - Platform key enabled: must have ANTHROPIC_API_KEY, must NOT have CLAUDE_CODE_OAUTH_TOKEN
    #   - Neither: both must be absent
    await container_reload(container)
    was_already_running = getattr(container, "status", None) == "running"
    mcp_key_match = check_agent_mcp_key_matches(container, agent_name)  # #1854: one verdict, used twice
    needs_recreation = (
        not await check_shared_folder_mounts_match(container, agent_name) or
        not check_public_folder_mount_matches(container, agent_name) or
        not check_api_key_env_matches(container, agent_name) or
        not check_github_pat_env_matches(container, agent_name) or
        not check_resource_limits_match(container, agent_name) or
        not check_full_capabilities_match(container, agent_name) or
        not check_guardrails_env_matches(container, agent_name) or
        not check_agent_auth_token_env_matches(container, agent_name) or
        not check_pull_mode_env_matches(container, agent_name) or   # #3590, flag only
        not mcp_key_match
    )

    # #3813: name drift (AGENT_NAME env or trinity.agent-name label present and
    # != the live name) recreates on COLD start only, like the image predicate.
    if not needs_recreation and not was_already_running:
        needs_recreation = not check_agent_name_env_matches(container, agent_name)

    # trinity-enterprise#1388: an OpenCode container whose OPENROUTER_API_KEY or
    # OPENCODE_DEFAULT_PROVIDER_BASE_URL differs from the platform settings is
    # recreated on COLD start only; other runtimes and ephemeral agents never.
    if not needs_recreation and not was_already_running:
        if not check_opencode_provider_env_matches(container):
            needs_recreation = not is_ephemeral

    # #1809: image predicate — a rebuilt trinity-agent-base is adopted on the
    # next COLD start. Lazy (the Docker round-trip runs only when no other
    # predicate already fired), gated on `not was_already_running` (a start of
    # a RUNNING agent stays an idempotent no-op — never an image-driven kill),
    # skipped for ephemeral ghosts (volume-less; a recreate would destroy their
    # workspace), and fail-open on every unreadable state (WARNING-logged).
    if not needs_recreation and not was_already_running:  # + not is_ephemeral
        if not await check_base_image_matches(container, agent_name):
            needs_recreation = True  # recreate_reason = "image_drift"

    # #1816: structural AC2 gate — a RUNNING trinity-system is never recreated,
    # whatever the predicates say. Independent of predicate count, so a future
    # tenth predicate cannot reopen the hole. Honest, not silent: the caller
    # gets recreate_deferred="system_agent_running" and the remedy is named.
    recreate_deferred = None
    if needs_recreation and was_already_running and is_system_agent_name(agent_name):
        needs_recreation, recreate_reason = False, None
        recreate_deferred = "system_agent_running"

    if needs_recreation:
        # Recreate container with updated config
        # (sets CLAUDE_CODE_OAUTH_TOKEN if subscription, removes ANTHROPIC_API_KEY, or vice versa).
        # Resolves the container's OWN image tag fresh — this is what adopts a
        # rebuilt base image — leaves the image's own labels to Docker (#5477),
        # and tolerates the concurrent-start race (remove NotFound → proceed;
        # run 409 name-conflict → adopt the winner's container) (#1809).
        await recreate_container_with_updated_config(agent_name, container, "system")
        container = get_agent_container(agent_name)

    await container_start(container)

    # NOTE: Trinity platform instructions are now injected at runtime via
    # --append-system-prompt on every chat/task request (Issue #136).
    # No file-based injection needed on startup.

    # #421: Skip credential/skill injection on an idempotent start against a
    # container that was already running and did not need recreation — the
    # workspace volume still carries `.env` and `.claude/skills/`, so the
    # HTTP injections are redundant and can collide with a busy agent.
    skip_injection = was_already_running and not needs_recreation
    if skip_injection:
        credentials_result = {"status": "skipped", "reason": "container_already_running"}
        skills_result = {"status": "skipped", "reason": "container_already_running"}
    else:
        # 1. Import credentials from encrypted .credentials.enc file (CRED-002)
        credentials_result = await inject_assigned_credentials(agent_name)
        # 2. Inject assigned skills from the Skills page
        skills_result = await inject_assigned_skills(agent_name)

    # 3. Inject read-only hooks if enabled
    read_only_result = {"status": "skipped", "reason": "not_enabled"}
    read_only_data = db.get_read_only_mode(agent_name)
    if read_only_data.get("enabled"):
        read_only_result = await inject_read_only_hooks(agent_name, read_only_data.get("config"))

    # 4. #2069: creation-parity `.gitignore` merge — gated on the DB
    #    auto_sync_enabled flag (the persisted owner intent the runtime honors).
    if db.get_git_auto_sync_enabled(agent_name):
        git_service.spawn_gitignore_merge_after_clone(agent_name)

    # 5. ent#615: install the git credential helper and remove any embedded
    #    credential from this agent's remotes. Same fire-and-forget shape, and
    #    DELIBERATELY NOT behind #2069's gate — whether an agent auto-syncs has
    #    nothing to do with whether its `.git/config` holds a token, and copying
    #    that gate would silently skip every agent that does not. Idempotent,
    #    and it refuses rather than stripping a credential it could not replace.
    git_service.spawn_git_remote_token_scrub(agent_name)

    return {
        "message": f"Agent {agent_name} started",
        "credentials_injection": credentials_result.get("status", "unknown"),
        "credentials_result": credentials_result,
        "skills_injection": skills_result.get("status", "unknown"),
        "skills_result": skills_result,
        "read_only_injection": read_only_result.get("status", "unknown"),
        "read_only_result": read_only_result
    }
```

**Startup Injection Order** (After container.start()):
1. **Credentials** (`inject_assigned_credentials`, :68) - CRED-002: Decrypt `.credentials.enc` and write files
2. **Skills** (`inject_assigned_skills`, :127) - Write skill files to `~/.claude/skills/{name}/SKILL.md`
3. **Read-Only Hooks** (`inject_read_only_hooks`, :218-230) - If read-only mode enabled

> **Issue #421 Note**: Steps 1 and 2 are skipped when the container was already running AND no recreation was needed. The workspace volume preserves `.env` and `~/.claude/skills/` across restarts, so the HTTP injections would be redundant and previously generated `Credential import attempt N failed: All connection attempts failed` noise when the agent was under load. Recreation (shared folders, auth env vars, resource limits, capabilities, guardrails) still triggers injection because the container is effectively fresh.

> **Issue #136 Note**: Trinity platform instructions (`inject_trinity_meta_prompt`) were removed from the startup sequence. They are now injected at runtime via `--append-system-prompt` on every chat/task request. See `system-wide-trinity-prompt.md`.
>
> **SUB-002 Note**: Subscription tokens are no longer injected post-start. They are set as `CLAUDE_CODE_OAUTH_TOKEN` env var at container creation/recreation time, before the container starts.

**Container Recreation Triggers:**
- **Shared folder changes**: Mounts added/removed based on `shared_folder_config`
- **Auth env var changes** (SUB-002): `ANTHROPIC_API_KEY` and/or `CLAUDE_CODE_OAUTH_TOKEN` added/removed based on `use_platform_api_key` AND subscription assignment. Three-way check ensures mutual exclusion.
- **Resource limit changes**: Memory/CPU limits updated in database
- **Capabilities changes**: System-wide full_capabilities setting changed
- **Base image drift** (#1809): the container's own `Config.Image` **tag** no longer resolves to the image id it runs. Evaluated lazily and **only on a cold start** — see below.
- API key retrieval uses `get_anthropic_api_key()` from `services/settings_service.py`

**Base-image drift — 3-state core, boolean wrapper (#1809 / #1816):**

```python
async def check_base_image_state(container, agent_name) -> Literal["match", "drift", "unknown"]
async def check_base_image_matches(container, agent_name) -> bool:   # unchanged signature
    return await check_base_image_state(container, agent_name) != "drift"
```

The four fail-open exits (no image id/reference on the container, `ImageNotFound`, any other Docker error)
return `"unknown"` instead of a bare `True`, so a caller that wants to *report* drift can tell "the image
is current" from "the check could not run". `start_agent_internal` consumes only the boolean, so #1809's
behaviour is byte-identical: `unknown → True`, `match → True`, `drift → False`. The 3-state exists because
`system_agent_service`'s staleness alarm (#1816) cannot be built on a boolean whose `True` conflates
"current" with "the check failed" — alarming on that would recreate the #1809 symptom one layer up. One
comparison, one place: `system_agent_service` must contain **no** hand-rolled image-id comparison
(source-pinned).

**Fleet report (#4483):** the same 3-state predicate feeds `services/fleet_image_service.py`, which
reports and never acts. `run_once()` reads `agent_container_states()` (tri-state, #2196), runs
`check_base_image_state` for each running, non-ephemeral agent other than `trinity-system`, and keeps
**one** platform alert — `fleet_base_image_stale:fleet`, on the system agent's queue — naming the agents
whose state is `drift`. `platform_alerts.observe` updates the pending row as the set changes and
`platform_alerts.clear` ends it when a pass proves every agent current. The same alert is raised when
`trinity-agent-base:latest`'s `trinity.base-image-version` label is older than the backend's release
version (`compare_versions`): on an update path that never rebuilt the image no agent drifts, so drift
alone would stay silent. `unknown` — Docker unreadable, a failed comparison, a label that is absent or
not `X.Y.Z[-rcN]` — files nothing and ends nothing. `FleetImageCheckService` runs it 25s after boot and
every 10 minutes under the `fleetimage:leader` lease (fail-open); started in
`main.py::_schedule_watch_loops`. Adoption is still the cold start only.

**Managed-hooks report (trinity-enterprise#1176):** the same leased cycle then runs
`services/managed_hooks_check_service.run_once()`, whose failure never breaks the image check. It reads
`/health` of every running, non-ephemeral agent (the system agent included; 3 s cap, 8 at a time, no
breaker bookkeeping) and keeps **one** alert, `managed_hooks_skipped:fleet` (high), naming the agents whose
`guardrails_registration` reads `skipped`: Claude Code is not applying the managed hooks, so the agent
refuses restricted turns ([agent-runtime.md](../architecture/agent-runtime.md)). Docker unreadable leaves
the alert as it is; an agent with no answer holds it only if the alert's pending row names it. The named
set is read from that row (`context.agents`) on every pass, never kept in the process (#4778), so a backend
restart or a lease move does not let an agent the alert never named keep it open; a row whose list cannot
be read lets any silent agent hold it. An image from before the field reads clean.

Related: `409 env_unreadable` (credential sink, Nevermined delegation) names the older agent image and
the restart when the agent's read answer carries no `missing` list (`agent_env_read.image_predates_missing`).

**System-aware `check_full_capabilities_match` (#1816):** the predicate compares the
`trinity.full-capabilities` label against the admin-settable **fleet** default, but `trinity-system` runs
`FULL_CAPABILITIES` by contract (package installation). On an `agent_full_capabilities=false` install,
pinning the system agent's label to `'true'` would produce a mismatch that can never converge — a recreate
on every start, forever. So the predicate returns `True` for the system agent, and
`recreate_container_with_updated_config` takes a keyword-only `full_capabilities: Optional[bool]` override
so the writer honours the same contract. Both sit behind **one** shared `helpers.is_system_agent_name()` — deliberately a NAME test rather than the
DB-backed `db.is_system_agent`, which can fail and which also honours the `is_system` ownership flag (a
failure that flipped this answer would either recreate the orchestrator or leak full capabilities to any
`is_system`-flagged row). So
writer and checker cannot disagree. `None` (every existing caller) = today's fleet-derived behaviour.

**Restart policy — unconditional, #2541** *(retired #1816's carry-forward)*:
`_provision_folders_and_run_agent_container` bakes `restart_policy=AGENT_RESTART_POLICY`
(`{"Name": "unless-stopped"}`, from `capabilities.py`) on **every** call, like every other property at that
call site. #1816 had it as a keyword-only `restart_policy: Optional[dict]` read from the old container's
`HostConfig` and forwarded only when `Name` was non-empty — faithful, and therefore sticky: it carried
Docker's default `no` forward forever, which is why the 2026-09-04 power-off left 8 of 19 agents Exited for
~42 hours. The tail's *other* caller, `recreate_missing_container` (#1559 recovery), passed nothing at all,
so a recovered agent was rebuilt on `no` even when it had `unless-stopped`. The keyword and the
`old_host_config` extraction are both **deleted** — keeping the latter would recreate the dead-variable
shape #1816 was filed to fix. #1816's intent (`trinity-system` never loses `unless-stopped` across a
recreate) now holds fleet-wide by construction. See [container-capabilities.md](container-capabilities.md)
→ Container Restart Policy.

**Pull-worker opt-in — one owner, #3590** *(the same shape as #2541, one property later)*: the
`TRINITY_PULL_MODE` / `TRINITY_MAX_PARALLEL_TASKS` pair is applied by `pull_mode.apply_pull_mode_env`
(pop `PULL_MODE_ENV_KEYS`, then `.update(pull_mode_env_vars(name))`) from **all three** env assemblers —
`crud._build_env_vars`, `recreate_container_with_updated_config` and `recreate_missing_container`. The
rebuild-from-nothing path re-derives its env independently and had never applied the opt-in, so
`docker rm -f` + `POST /start` rebuilt a pilot with no worker while `is_pull_pilot_agent` (allowlist only)
kept routing its work to the durable queue — every task sat `queued`, no log line, agent reported healthy.
`test_1811`'s literal-key parity scan could not see it: the keys reach create through a helper call, and it
scans `_build_base_env`, one of six create sub-builders. Guard: `tests/unit/test_3590_rebuild_pull_env.py`
drives the real `recreate_missing_container` and guards the writer set by AST in two halves: the three known
assemblers are pinned on the call, and an unknown fourth is *found* — every caller of the shared provision tail
must call the helper, and every `containers_run(..., environment=)` site under `services/` (rglob) must be a
registered runner. `system_agent_service._create_system_agent` is registered with its reason: `trinity-system`
assembles its own env and is not a pull pilot; if an operator ever lists it, the predicate recreates it on its
next cold start through the drift path, which applies the helper. The drift predicate
`check_pull_mode_env_matches` (tenth term of the `needs_recreation` chain; the #1809 image check runs after
it) compares the baked flag with the allowlist in both directions (pre-flag container on a pilot, stale flag after de-pilot) and
NOT the pool size (#3039's live resize); unobserved attrs match, never a 500 on the start path. Canary B-08
`workers_missing` (#2840) still reports the state; it no longer needs a manual recreate to clear it.

**Canonical cold restart — `restart_agent_internal` (#1860)** (`src/backend/services/agent_service/lifecycle.py:469-488`, directly after `start_agent_internal` :257):

```python
async def restart_agent_internal(agent_name: str, *, stop_timeout: int = 30) -> dict
```

Explicit `container_stop(container, timeout=stop_timeout)` (:487), then the full `start_agent_internal` path (:488); returns its result dict unchanged. The explicit stop is **load-bearing**: the #1809 image-drift predicate runs only on a COLD start (`not was_already_running`), and starting a running agent is a deliberate idempotent no-op — so a restart that should adopt a rebuilt base image must stop first. A missing container falls through to `start_agent_internal`, which rebuilds it from persisted config (#1559, live ownership row) or 404s. This helper is the one home for the stop→start shape and the future home of #1817's per-agent start lock; `routers/system_agent.py`, `routers/systems.py`, and `services/subscription_auto_switch.py` still carry inline copies (consolidation deferred to #1817).

**First consumer — `restart_fleet`** (`POST /api/ops/fleet/restart`, `src/backend/routers/ops.py:234-560`): each agent routes `container is None` guard → `restart_agent_internal(agent_name)` (:425-427) instead of the old raw `container_stop`+`container_start`, so a fleet restart applies pending config drift and adopts a rebuilt base image exactly like a manual stop → start. Semantics:

- **Skips**: system agent (:302-312) AND ephemeral ghosts (:314-330) — the config-drift predicates are not ephemeral-gated, so a cold start could recreate a drifted ghost and destroy its volume-less workspace (ent#69 "ghosts never recreate"); GC owns ghost lifecycle. Pre-existing `filter_status` / `system_prefix` / not-running skips unchanged.
- **Principals**: `reject_agent_principal` beside `assert_admin` (:256-260) — the endpoint now *replaces* containers, and escalating a handler's destructiveness re-prices every principal that could already reach it (Invariant #8, the #1816 rule).
- **Single-flight** (#1919-hardened): Redis SETNX lock `ops:fleet_restart` (:42-48, :267-282) — a second caller gets 409 `fleet_restart_in_progress`; **2100s TTL** bounds a crashed holder, sized above the slowest single agent (skill injection is bounded by `skill_service._INJECT_LOCK_TTL_SECONDS`=1800; constants comment-linked so retuning either side re-opens the math visibly). The per-iteration refresh is an **ownership-checked pre-action gate**: one Lua script (`SingleFlightLock.refresh_if_owned(retake_lapsed=True)`, #4028 — compare and renew inside Redis, so it can never land on a successor's lease; the shared `redis_breaker_util.LEASE_*_LUA` scripts the release uses too). **Foreign** token ⇒ a concurrent caller holds the lock: warn (never token values) + stop the loop — completed restarts stand, `summary`/audit carry `stopped_early="lease_lost_foreign"` + `processed` (partial-run honesty; the gate *shrinks* the dual-run window to one in-flight agent, it cannot eliminate it — per-agent start locks are #1817). **Absent** token ⇒ lapsed and unclaimed at the refresh: re-taken with `SET NX` inside the same script and the run continues (`lease_reacquired` audited; not proof nobody ran inside the lapse). A refresh Redis error (or an unreadable reply) is fail-open (throttled single warning per run) — never treated as loss. `list_all_agents_fast()` sits INSIDE the `try` (:300-304, `agents` pre-initialized for the `finally`-audit read) so nothing can leak the lock between acquire and release; an abnormal exit marks the audit `stopped_early="error"` + exception class name (:493-499), distinguishing an aborted run from an empty fleet. Release is the Lua compare-and-delete of the holder's own token, attempted even after detected loss (foreign-safe by construction — skipping it on a false "absent" would self-lockout the fleet for the TTL); fail-open when Redis is down. Guards the client-timeout-retry race (a retried POST interleaving stop/start with the still-running first loop — the #799/#1817 wedge class).
- **Result surfacing**: per-agent entries explicitly copy `recreated` / `recreate_reason` / `credentials_injection` / `skills_injection` (:369-377) — the #1809 allowlist learning: this router builds its own result dicts, service fields do NOT flow through on their own — and `summary.recreated` counts replacements (:481). Failure rows never carry a raw exception message — HTTPException `.detail` (platform-authored) or the exception class name only, full text + traceback in the backend log (`py/stack-trace-exposure`, :396-418); a failed recreate that leaves NO container gets an actionable error naming `POST /api/agents/{name}/start` (#1559) as the recovery path (:414-418).
- **Audit as durable record**: a partial-safe `fleet_restart` entry (`AuditEventType.SYSTEM`) is written in `finally` (:518-543) with totals + a per-agent `recreated: {name: reason}` map + the #1919 honesty keys (`processed`, `stopped_early`, `error` class, `lease_reacquired`) — the sequential loop can outlast proxy timeouts (nginx 60s / Cloudflare ~100s), so a client 504/524 does NOT mean the restart failed; the outcome lands here. `invalidate_context_stats_cache()` (:505) and the lock release run before the awaited audit call, so a shutdown `CancelledError` at the await can't leave the lock held for a full TTL.

**Second consumer — one agent, for a host operator (#5450)** (`POST /api/internal/agents/{name}/restart`, `routers/internal.py::internal_agent_restart` → `fleet_ops_service.restart_agent_for_operator`): gated by `X-Internal-Secret`, for an operator with no admin login. It refuses the system agent, ephemeral agents and an agent that is not running (409) before anything is touched. From the stop on it writes an `agent_lifecycle` / `restart` audit entry, failures included. Use it to move an agent on the managed model source onto a new base image: a recreate from a process beside the backend is refused there (`model_source_not_loaded`, trinity-enterprise#1893).

**Authentication Model** (Updated 2026-03-03 for SUB-002):

Claude Code checks credentials in **priority order** (highest first):

1. **API key**: `ANTHROPIC_API_KEY` environment variable -- if present, Claude Code uses this and **ignores** OAuth
2. **Subscription OAuth** (SUB-002): `CLAUDE_CODE_OAUTH_TOKEN` env var set at container creation/recreation
3. **OAuth session** (manual login): User runs `/login` in web terminal

**Critical**: Because `ANTHROPIC_API_KEY` takes precedence, the env var must be **absent** from the container when a subscription is assigned. The two auth env vars are mutually exclusive. This is enforced by:

- `check_api_key_env_matches()` (`helpers.py:367-405`): Three-way check on every agent start. If subscription assigned: must have `CLAUDE_CODE_OAUTH_TOKEN` with correct value, must NOT have `ANTHROPIC_API_KEY`. If platform key: must have `ANTHROPIC_API_KEY`, must NOT have `CLAUDE_CODE_OAUTH_TOKEN`. If neither: both must be absent. Returns `False` to trigger container recreation on any mismatch.
- `recreate_container_with_updated_config()` (`lifecycle.py:243-403`): When rebuilding the container, checks `db.get_agent_subscription_id()`. If a subscription exists, sets `CLAUDE_CODE_OAUTH_TOKEN` from `db.get_subscription_token()` and removes `ANTHROPIC_API_KEY`. If no subscription but platform key enabled, sets `ANTHROPIC_API_KEY` and removes `CLAUDE_CODE_OAUTH_TOKEN`. Otherwise removes both.
- `assign_subscription_to_agent` endpoint (`subscriptions.py:184-259`): Assigning a subscription to a **running** agent triggers a restart (stop + start) so the container is recreated with `CLAUDE_CODE_OAUTH_TOKEN` env var.
- `clear_agent_subscription` endpoint (`subscriptions.py:262-311`): Clearing a subscription from a **running** agent triggers a restart to remove the token and restore the API key.

The mandatory `ANTHROPIC_API_KEY` check was removed from Claude Code execution functions, allowing headless calls (scheduled tasks, MCP triggers, parallel tasks) to work with subscription authentication.

**Container Recreation** (`src/backend/services/agent_service/lifecycle.py:243-403`):
Handles recreating containers with updated volume mounts and environment variables. Subscription-aware (SUB-002): checks `db.get_agent_subscription_id()` to manage auth env vars. Three cases:
- **Subscription assigned**: Sets `CLAUDE_CODE_OAUTH_TOKEN` from `db.get_subscription_token()`, removes `ANTHROPIC_API_KEY`
- **Platform key enabled (no subscription)**: Sets `ANTHROPIC_API_KEY` from `get_anthropic_api_key()`, removes `CLAUDE_CODE_OAUTH_TOKEN`
- **Neither**: Removes both `ANTHROPIC_API_KEY` and `CLAUDE_CODE_OAUTH_TOKEN`

#### Stop Agent (`src/backend/routers/agents.py:473-497`)
```python
@router.post("/{agent_name}/stop")
async def stop_agent_endpoint(agent_name: AuthorizedAgentByName, request: Request, current_user: CurrentUser):
    """
    Stop an agent.

    Note: Uses AuthorizedAgentByName dependency for authorization check.
    """
    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    await container_stop(container)

    # Broadcast WebSocket (both main + filtered/Trinity Connect), return stop result
```

#### Get Agent Logs (`src/backend/routers/agents.py:504-520`)
```python
@router.get("/{agent_name}/logs")
async def get_agent_logs_endpoint(agent_name: AuthorizedAgentByName, request: Request, tail: int = 100):
    """
    Get agent container logs.

    Note: Uses AuthorizedAgentByName dependency - users can only view logs
    for agents they have access to.
    """
```

#### Bulk Endpoints (Dashboard)

| Endpoint | Line | Description |
|----------|------|-------------|
| `GET /api/agents/context-stats` | :157-160 | Context window stats and activity state for all accessible agents |
| `GET /api/agents/execution-stats` | :163-229 | Task counts, success rates, costs, schedule counts. Params: `hours` (default 24), `include_7d` (boolean for 7-day dual stats). `success_rate` / `success_rate_7d` are percentages over FINISHED runs, `success / (success + failed)`, and `null` when no run in the window has finished: running, queued, skipped and cancelled runs are in neither part (#5127, one rule in `db/schedules/_common.finished_success_rate`) |
| `GET /api/agents/autonomy-status` | :232-237 | Autonomy status for all accessible agents |
| `GET /api/agents/{name}/token-stats` | — | Per-agent cost/token stats from `schedule_executions`: lifetime, 24h, 7d, daily breakdown (7 items), trend % vs avg (#250) |
| `GET /api/agents/slots` | :240-265 | Slot state (`max`/`active`) for all agents. Returns `BulkSlotState` model with timestamp |

#### Queue Management Endpoints

| Endpoint | Line | Description |
|----------|------|-------------|
| `GET /api/agents/{agent_name}/queue` | :537-543 | Get execution queue status for an agent |
| `POST /api/agents/{agent_name}/queue/clear` | :546-552 | Clear all queued executions |
| `POST /api/agents/{agent_name}/queue/release` | :555-561 | Force release agent from running state |

#### Activity Stream Endpoints

None in `routers/agents.py` — the per-agent `GET /api/agents/{agent_name}/activities` and `GET /api/agents/activities/timeline` had no callers and were removed in #3434. The cross-agent timeline is `GET /api/activities/timeline` (`routers/activities.py`); see [activity-stream.md](activity-stream.md).

### Docker Service (`src/backend/services/docker_service.py`)

**Key Functions:**

| Function | Line | Purpose |
|----------|------|---------|
| `get_agent_container()` | 18-28 | Get container by name from Docker API |
| `get_agent_status_from_container()` | 31-83 | Convert Docker container to AgentStatus model. Name extracted via `container.name.removeprefix("agent-")` (fixed from `.replace()` which broke agents with "agent" in name) |
| `list_all_agents()` | 86-98 | List all containers with full metadata (slower, uses `container.attrs`) |
| `list_all_agents_fast()` | 101-159 | **Fast listing using labels only** - avoids slow Docker API calls (~50ms vs 2-3s) |
| `get_agent_by_name()` | 162-167 | Get specific agent status |
| `get_next_available_port(exclude=None)` | — | Find next SSH port (2222+) — **#2215:** strict label scan (`_existing_agent_ports_strict`, raises on a Docker listing fault instead of degrading to `[]`), `is_port_available` (netns-blind weak filter), then a per-port Redis SETNX reservation as the LAST gate; fail-open to unreserved when Redis is down (crud's bind-conflict retry converges) |

> **Performance Note (2026-01-12)**: `list_all_agents_fast()` was added to optimize agent listing. It extracts data ONLY from container labels, avoiding expensive Docker operations like `container.attrs`, `container.image`, and `container.stats()`. This reduced `/api/agents` response time from ~2-3s to <50ms.

**Status Normalization:**
```python
# Docker statuses: created, running, paused, restarting, removing, exited, dead
docker_status = container.status
if docker_status in ("exited", "dead", "created", "restarting"):  # #2541
    normalized_status = "stopped"
elif docker_status == "running":
    normalized_status = "running"
else:
    normalized_status = docker_status  # paused, removing, etc.
```

These six lines exist **twice** — in `get_agent_status_from_container` and inline in
`list_all_agents_fast` — so a change applied to one reaches one API surface only; a third mapping,
`agent_container_states` (#2196), collapses to `"running" if … else "stopped"`. **#2541** added
`restarting` to the stopped tuple in **both** copies, making all three agree. That state was
effectively unreachable while `trinity-system` was the only container with a restart policy; now every
agent has one, and `restarting` is precisely what a fleet shows while recovering from the host reboot
`unless-stopped` exists to survive. Passed through verbatim it matched **neither** of
`stores/agents.js`'s exact-equality filters (`runningAgents` / `stoppedAgents`), so the agent appeared
in neither list. Extracting the duplicated block into one helper is the cleaner shape and is
deliberately **not** bundled with the fix.

---

## Database Layer (`src/backend/db/agents.py`)

### Batch Metadata Query (N+1 Fix) - Added 2026-01-12

**Problem**: `get_accessible_agents()` was making 8-10 database queries PER agent, totaling 160-200 queries for 20 agents.

**Solution**: `get_all_agent_metadata()` (lines 467-529) fetches ALL agent metadata in a SINGLE JOIN query:

```python
def get_all_agent_metadata(self, user_email: str = None) -> Dict[str, Dict]:
    """
    Single query that joins all related tables:
    - agent_ownership (owner, is_system, autonomy_enabled, resource limits)
    - users (owner username/email)
    - agent_git_config (GitHub repo/branch)
    - agent_sharing (share access check)

    Returns dict keyed by agent_name.
    """
```

**Usage in `get_accessible_agents()` (helpers.py:83-153)**:
```python
# Before (N+1 problem):
for agent in all_agents:
    can_access = db.can_user_access_agent(...)     # 2-4 queries
    owner = db.get_agent_owner(...)                 # 1 query
    is_shared = db.is_agent_shared_with_user(...)   # 2 queries
    autonomy = db.get_autonomy_enabled(...)         # 1 query
    git_config = db.get_git_config(...)             # 1 query
    limits = db.get_resource_limits(...)            # 1 query

# After (batch query):
all_metadata = db.get_all_agent_metadata(user_email)  # 1 query for ALL
for agent in all_agents:
    metadata = all_metadata.get(agent_name)           # dict lookup
```

**Result**: Database queries reduced from 160-200 to 2 per `/api/agents` request.

**Exposed on DatabaseManager** (`database.py:845-850`):
```python
def get_all_agent_metadata(self, user_email: str = None):
    return self._agent_ops.get_all_agent_metadata(user_email)
```

### Tables

**agent_ownership** (summary — full DDL in `src/backend/db/schema.py:67-97` / `architecture.md`)
```sql
CREATE TABLE agent_ownership (
    id INTEGER PRIMARY KEY,
    agent_name TEXT UNIQUE,
    owner_id INTEGER REFERENCES users(id),
    created_at TEXT,
    ...
)
```

**agent_schedules** (for scheduled tasks)
```sql
CREATE TABLE agent_schedules (
    id TEXT PRIMARY KEY,
    agent_name TEXT NOT NULL,
    schedule_type TEXT NOT NULL,
    cron_expression TEXT,
    ...
)
```

**agent_git_configs** (Phase 7 - GitHub-native agents)
```sql
CREATE TABLE agent_git_configs (
    agent_name TEXT PRIMARY KEY,
    github_repo TEXT NOT NULL,
    working_branch TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    ...
)
```

**mcp_api_keys** (Agent-to-Agent collaboration — same table as user keys; rows are scoped by `scope` and `agent_name`)
```sql
CREATE TABLE mcp_api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_hash TEXT UNIQUE NOT NULL,
    user_id INTEGER NOT NULL,
    agent_name TEXT,                 -- set for agent-scoped rows
    scope TEXT DEFAULT 'user',       -- 'user' | 'agent' | 'system'
    ...
)
```
Auto-generated on agent creation with `scope='agent'`, `agent_name=<this agent>`, owned by the creating user. Full DDL in `src/backend/db/schema.py:115-131` / `architecture.md`.

### Operations (`src/backend/db/agents.py`)

| Method | Line | Purpose |
|--------|------|---------|
| `register_agent_owner()` | 38-55 | Record owner on creation |
| `get_agent_owner()` | 57-70 | Get owner info |
| `delete_agent_ownership()` | 85-94 | Delete ownership + cascade shares |
| `can_user_access_agent()` | 96-115 | Check if user can view agent |
| `can_user_delete_agent()` | 117-132 | Authorization check (owner or admin) |

---

## Docker Configuration

### Container Labels (`src/backend/services/agent_service/crud.py:353-362`)
| Label | Purpose |
|-------|---------|
| `trinity.platform=agent` | Identifies Trinity agents |
| `trinity.agent-name` | Agent name |
| `trinity.ssh-port` | SSH port number |
| `trinity.cpu` | CPU allocation |
| `trinity.memory` | Memory limit |
| `trinity.created` | Creation timestamp (ISO format) |
| `trinity.template` | Template used (empty string if none) |

### Container Security Constants (`src/backend/services/agent_service/capabilities.py`, re-exported from `lifecycle.py`)

**2026-01-14 Security Fix**: All container creation paths now use centralized capability constants for consistent security.

**2026-05-13 (Issue #602 Phase 3c, PR #830)**: `SYS_PTRACE` / `MKNOD` / `NET_RAW` / `FSETID` dropped from FULL set (each was a documented escalation primitive — SYS_PTRACE in particular closes the AISEC-C2 heap-read OAuth-exfil path). Constants moved to a stdlib-only `capabilities.py` sibling so `tests/unit/test_capability_set.py` can import them without dragging the docker / fastapi / database transitive imports of `lifecycle.py`. `lifecycle.py` re-exports the names so runtime callers (`crud.py`, `system_agent_service.py`) are unchanged.

```python
# Restricted mode capabilities - minimum for agent operation (default)
RESTRICTED_CAPABILITIES = [
    'NET_BIND_SERVICE',  # Bind to ports < 1024
    'SETGID', 'SETUID',  # Change user/group (for su/sudo)
    'CHOWN',             # Change file ownership
    'SYS_CHROOT',        # Use chroot
    'AUDIT_WRITE',       # Write to audit log
]

# Full capabilities mode - adds package installation support
FULL_CAPABILITIES = RESTRICTED_CAPABILITIES + [
    'DAC_OVERRIDE',      # Bypass file permission checks (needed for sudo apt)
    'FOWNER',            # Bypass permission checks on file owner
    'KILL',              # Send signals to processes
]
```

### Security Options (Applied Consistently)

All container creation paths (`crud.py`, `lifecycle.py`, `system_agent_service.py`) now apply:

```python
# Always apply AppArmor for additional sandboxing
security_opt=['apparmor:docker-default'],
# Always drop ALL capabilities first (defense in depth)
cap_drop=['ALL'],
# Add back only the capabilities needed for the mode
cap_add=FULL_CAPABILITIES if full_capabilities else RESTRICTED_CAPABILITIES,
read_only=False,
# Always apply noexec,nosuid to /tmp for security (#1231: size is
# operator-tunable via AGENT_TMP_SIZE, default 512m; the flags are fixed)
tmpfs=AGENT_TMPFS_MOUNT,          # {'/tmp': 'noexec,nosuid,size=512m'}
# #1871: always bound the container's json-file log. Docker's driver has no
# default max-size/max-file, so an uncapped log grows until the Docker data
# root fills and dockerd wedges. Creation-time — existing agents adopt on
# recreate, not restart.
log_config=AGENT_LOG_CONFIG,      # {'type': 'json-file', 'config': {'max-size': '10m', 'max-file': '3'}}
```

**Files Using These Constants**:
| File | Line | Usage |
|------|------|-------|
| `services/agent_service/capabilities.py` | — | Definitions (stdlib-only, test-importable) |
| `services/agent_service/lifecycle.py` | 94 | Re-exports `RESTRICTED_CAPABILITIES` / `FULL_CAPABILITIES` / `PROHIBITED_CAPABILITIES` |
| `services/agent_service/crud.py` | 615 | Agent creation |
| `services/agent_service/lifecycle.py` | 535 | Container recreation |
| `services/system_agent_service.py` | 251 | System agent creation (FULL_CAPABILITIES only) |

### Network Isolation (line 645)
- Network: `trinity-agent-network` (Docker network)
- Only SSH port (22) mapped externally via `ports={'22/tcp': config.port}`
- UI port (8000) NOT exposed - accessed via backend proxy at `/api/agents/{name}/ui/`

### Resource Limits (line 646-647)
```python
mem_limit=config.resources.get('memory', '4Gi'),
cpu_count=int(config.resources.get('cpu', '2'))
```

### Persistent Volume (line 542-561)
```python
# Create per-agent persistent volume for /home/developer (Pillar III: Persistent Memory)
agent_volume_name = f"agent-{config.name}-workspace"
volumes = {
    ...
    agent_volume_name: {'bind': '/home/developer', 'mode': 'rw'}  # Persistent workspace
}
```

### Trinity Meta-Prompt Volume (line 569-574)
```python
# Mount Trinity meta-prompt for agent collaboration guidance
container_meta_prompt_path = Path("/trinity-meta-prompt")
host_meta_prompt_path = os.getenv("HOST_META_PROMPT_PATH", "./config/trinity-meta-prompt")
if container_meta_prompt_path.exists():
    volumes[host_meta_prompt_path] = {'bind': '/trinity-meta-prompt', 'mode': 'ro'}
```

---

## Side Effects

### WebSocket Broadcasts
| Event | Payload | Trigger |
|-------|---------|---------|
| `agent_created` | `{name, type, status, port, created, resources, container_id}` | After container.run() in crud.py |
| `agent_started` | `{name, credentials_injection}` | After container.start() + injections (agents.py:450-460) |
| `agent_stopped` | `{name}` | After container.stop() (agents.py:483-493) |
| `agent_deleted` | `{name}` | After container.remove() (agents.py:429-433) |

### Trinity Connect Filtered Broadcasts (Added 2026-02-05)

Agent start/stop events are now broadcast to both the main WebSocket and the filtered Trinity Connect WebSocket endpoint.

**Location**: `src/backend/routers/agents.py:456-460, 489-493`

```python
# Broadcast agent_started to main UI WebSocket
await manager.broadcast(json.dumps({"type": "agent_started", "name": agent_name, "data": {...}}))

# Broadcast to filtered Trinity Connect WebSocket (server-side filtering)
await filtered_manager.broadcast_filtered({"type": "agent_started", "name": agent_name, "data": {...}})
```

**Events Broadcast to Trinity Connect:**

| Event | Agent Name Field | Use Case |
|-------|------------------|----------|
| `agent_started` | `name` | External Claude Code waits for agent to be ready |
| `agent_stopped` | `name` | External Claude Code detects agent shutdown |

**Related Documentation**: [trinity-connect.md](trinity-connect.md) - Full feature flow for `/ws/events` endpoint

### Audit Logging
```python
await log_audit_event(
    event_type="agent_management",
    action="create|start|stop|delete",
    user_id=current_user.username,
    agent_name=config.name,
    resource=f"agent-{config.name}",
    ip_address=request.client.host if request.client else None,
    result="success|failed|unauthorized",
    details={...}
)
```

### Cascading Deletes (on agent deletion)
1. **Persistent Volume**: Agent workspace volume deleted
2. **Schedules**: All scheduled tasks removed from scheduler and database
3. **Git Config**: GitHub sync configuration deleted
4. **MCP API Key**: Agent's Trinity MCP access key revoked
5. **Permissions**: Agent-to-agent permissions deleted (source and target)
6. **Event Subscriptions**: Agent event subscriptions deleted (EVT-001)
7. **Skills**: Agent skill assignments deleted
8. **Shared Folders**: Shared folder config and shared volume deleted
9. **Tags**: Agent tags deleted (ORG-001)
10. **Avatar Files**: Cached avatar (`.webp`/`.png`), reference image (`_ref.png`), and all emotion variants deleted (AVATAR-001, AVATAR-002)
11. **Ownership**: Ownership record deleted
12. **Shares**: All shares cascade deleted via foreign key constraint

---

## Error Handling

| Error Case | HTTP Status | Message |
|------------|-------------|---------|
| Invalid agent name | 400 | "Invalid agent name - must contain at least one alphanumeric character" |
| Name taken (#4889) | 409 | One sentence why + what to do, from `name_claims.classify_name`: a live agent the caller manages ("An agent named 'x' already exists. Pick a different name, or delete 'x' first."), a renamed agent's former name ("…former name of agent 'y'… rename 'y' back"), a deleted agent whose volume is still mounted, or — for anything the caller cannot manage — the uniform ent#695 sentence "The agent name 'x' is in use or reserved by an agent you cannot manage." |
| Name of the caller's own deleted agent (#4889) | — | Not refused: the deleted agent moves to `<name>-deleted-<yyyymmdd>-<hex>` (volumes copied, record + every agent-keyed table re-keyed, originals removed), then the create proceeds. 503 when the copy or the original's removal fails (nothing lost) |
| Disallowed base image | 403 | "Base image '{image}' is not in the allowed image list" (SEC-172) |
| Agent not found | 404 | "Agent not found" |
| Permission denied (delete) | 403 | "You don't have permission to delete this agent" |
| Docker error | 500 | "Failed to create/start/stop agent: {error}" |
| Docker unavailable | 503 | "Docker not available - cannot create agents in demo mode" |

---

## Security Considerations

1. **Authentication**: All endpoints require `Depends(get_current_user)`
2. **Authorization**:
   - Delete requires `can_user_delete_agent()` (owner or admin)
   - Access requires `can_user_access_agent()` (owner, shared user, or admin)
3. **Container Security**: CAP_DROP ALL, no-new-privileges, AppArmor
4. **Base Image Allowlist** (SEC-172, 2026-03-26): `validate_base_image()` in `helpers.py` checks `base_image` against a configurable allowlist before any Docker operations. Default: `["trinity-agent-base:*"]`. Admin-configurable via `base_image_allowlist` system setting (JSON array of fnmatch patterns). Returns HTTP 403 for disallowed images. Applied in both `create_agent_internal()` and `recreate_container_with_updated_config()`.
5. **Network Isolation**: Agent UI not exposed externally, accessed via backend proxy
6. **Credential Protection**: Never logged, injected at runtime via environment variables
7. **Agent-scoped MCP Keys**: Each agent gets unique API key for Trinity MCP access

---

## Testing

**Prerequisites**:
- [ ] Backend running at http://localhost:8000
- [ ] Frontend running at http://localhost:3000
- [ ] Docker daemon running
- [ ] Logged in as test@example.com

**Test Steps**:

### 1. Create Agent
**Action**:
- Navigate to http://localhost:3000
- Click "Create Agent" button
- Enter name: "test-lifecycle"
- Select template: "local:default"
- Click "Create"

**Expected**:
- Agent appears in agent list
- Status shows "running"
- SSH port assigned (2290+)
- WebSocket broadcast received

**Verify**:
- [ ] UI shows agent card with name "test-lifecycle"
- [ ] API: `curl http://localhost:8000/api/agents` includes agent
- [ ] Docker: `docker ps | grep test-lifecycle` shows container
- [ ] Database: Query agent_ownership for record
- [ ] Container has correct labels: `docker inspect agent-test-lifecycle | grep trinity`

### 2. Start Agent
**Action**: Click "Start" button on stopped agent

**Expected**:
- Button shows loading spinner
- Status changes to "running"
- Toast notification appears
- WebSocket broadcast received with `credentials_injection` status
- Credentials, skills, and read-only hooks injected

**Verify**:
- [ ] UI shows "running" badge
- [ ] Docker: `docker inspect agent-test-lifecycle | grep '"Running": true'`
- [ ] Container accessible on internal network
- [ ] Audit log has `agent_management:start` event with `credentials_injection` in details

### 3. Stop Agent
**Action**: Click "Stop" button

**Expected**:
- Status changes to "stopped"
- Container stops but remains
- WebSocket broadcast received

**Verify**:
- [ ] UI shows "stopped" status
- [ ] Docker: Container exists but not running
- [ ] Can start again without recreating
- [ ] Audit log has `agent_management:stop` event

### 4. Delete Agent
**Action**: Click trash icon, confirm deletion

**Expected**:
- Agent removed
- Container deleted
- All associated resources cleaned up
- Redirected to dashboard

**Verify**:
- [ ] UI: Agent not in list
- [ ] Docker: `docker ps -a | grep test-lifecycle` returns nothing
- [ ] Database: No ownership record
- [ ] Sharing records cascade deleted
- [ ] Schedules deleted
- [ ] MCP API key deleted
- [ ] Avatar files deleted (if existed): `/data/avatars/{name}.webp`, `.png`, `_ref.png`, emotion variants
- [ ] Audit log has `agent_management:delete` event

**Edge Cases**:
- [ ] Duplicate name: Try creating "test-lifecycle" twice (should fail with 400)
- [ ] Unauthorized delete: Login as different user, try to delete (should fail with 403)
- [ ] Start running agent: Already running agent start should be idempotent
- [ ] Invalid template: Create with "github:invalid/repo" (should fail gracefully)
- [ ] Name sanitization: Create agent with name "Test Agent!" (should become "test-agent")

**Cleanup**:
- [ ] Delete any remaining test agents
- [ ] `docker ps -a | grep test-` - verify no orphans

**Unit tests (#1860 + #1919)**: `tests/unit/test_1860_fleet_restart_adoption.py` — 27 mocked tests for the fleet-restart path (adoption surfaced per agent, failure isolation, system/ephemeral skips, agent-principal 403, single-flight 409, audit `recreated` map, fail-open lock paths; #1919: 2-agent happy-path lease baseline, foreign-token stop + release-leaves-foreign, absent re-acquire win/lose, refresh-error scoped fail-open with release still deleting, EXPIRE→0 and EXPIRE-raise branches, first-iteration loss, bytes-token match, no-token-values-in-logs, listing-failure releases the lock + `stopped_early="error"` audit).

---

**Last Updated**: 2026-03-26
**Status**: Working (all CRUD operations functional)
**Issues**: None - agent lifecycle fully operational with service layer architecture

---

## Revision History

| Date | Changes |
|------|---------|
| 2026-10-12 | **#3590 — the #1559 rebuild bakes the pull-worker env**: `pull_mode.apply_pull_mode_env` is the one owner of the set-or-clear idiom, called from all three env assemblers (`crud._build_env_vars`, drift recreate, `recreate_missing_container`); `check_pull_mode_env_matches` joins the start-path drift chain (flag only, fail-safe on unobserved attrs) so a pilot running a pre-flag container — or a de-piloted agent still carrying the flag — is recreated on `POST /start`; two warnings where the path used to be silent (pool-size settings fallback; pull env applied with no `TRINITY_MCP_API_KEY`). Guard: `tests/unit/test_3590_rebuild_pull_env.py` (21; with the rebuild call removed four go red: the rebuild test, the mint-failure warning test, the AST writer-set pin and the provision-tail caller scan). See → Pull-worker opt-in. |
| 2026-09-07 | **#2541 — agent containers are born `unless-stopped`**: `AGENT_RESTART_POLICY` joins `AGENT_TMPFS_MOUNT` / `AGENT_LOG_CONFIG` in `capabilities.py` and is passed by all three create sites; the shared recreate tail bakes it **unconditionally**, which retires #1816's keyword-only `restart_policy` carry-forward and its now-dead `old_host_config` extraction — a faithful carry-forward carried Docker's default `no` forward forever, and the tail's other caller (`recreate_missing_container`, #1559) passed nothing at all. `restarting` now normalizes to `stopped` in **both** `docker_service` normalizers. Guard: `tests/unit/test_2541_restart_policy_parity.py`. Existing containers adopt on recreate — [AGENT_RESTART_POLICY_2026-09.md](../../migrations/AGENT_RESTART_POLICY_2026-09.md). |
| 2026-07-31 | **#1919 — fleet-restart lock hardening** (PR #1912 review follow-up): the per-iteration lease refresh became an ownership-checked pre-action gate (`lock_token_matches` shared helper in `redis_breaker_util`, foreign ⇒ stop with `stopped_early="lease_lost_foreign"` + `processed` partial-run honesty in summary/audit, absent ⇒ SETNX re-acquire + `lease_reacquired` audit flag, EXPIRE→0 = absent, refresh errors fail-open with one throttled warning); `list_all_agents_fast()` moved inside the `try/finally` (abnormal exit audited as `stopped_early="error"` + class name); TTL 900→2100 sized above `skill_service._INJECT_LOCK_TTL_SECONDS` (1800) so one slow agent can no longer outlive the whole lease. +11 unit tests. |
| 2026-07-31 | **#1860 — fleet restart adopts a rebuilt base image**: new canonical cold-restart helper `restart_agent_internal(agent_name, *, stop_timeout=30)` (`lifecycle.py:469-488` — explicit stop is load-bearing so the #1809 cold-start-only drift predicate can fire); `POST /api/ops/fleet/restart` routes each agent through it instead of raw stop+start, skips ephemeral ghosts (ent#69), adds `reject_agent_principal`, a single-flight `ops:fleet_restart` SETNX lock (409, 900s TTL, compare-and-delete release), explicit `recreated`/`recreate_reason`/injection field copy + `summary.recreated`, and a partial-safe `fleet_restart` audit entry written in `finally` with a per-agent `recreated: {name: reason}` map. Inline stop→start copies in `system_agent.py`/`systems.py`/`subscription_auto_switch.py` consolidate under #1817. See "Canonical cold restart" above. |
| 2026-07-30 | **ent#109 — one owner for git env across both rebuild paths**: `_apply_git_env_from_db(agent_name, env_vars, *, pat_gate)` is now the sole writer of the GitHub-sync env block for **both** `recreate_container_with_updated_config` (config drift) and `_apply_persisted_auth_env` → `recreate_missing_container` (rebuild from nothing). The first path seeds `env_vars` from the **old container** and re-derived only `GITHUB_PAT`, replaying whatever `GITHUB_REPO`/`GIT_SYNC_*` it happened to carry — and its one production caller, `start_agent_internal`, fires on nine config-drift predicates **and base-image drift at cold start**, so a base-image rebuild armed that replay fleet-wide. The **PAT gate is a required per-call-site parameter, never a default**: `per_agent_only` (config drift) preserves #211 verbatim so a global-only platform PAT is never injected into a previously-tokenless container; `effective` (rebuild-from-nothing) uses the 2-tier per-agent → global resolver. Sharing one gate is the ent#162 credential leak (`configure_push_remote` clears the push blackhole ⇒ a private KB can reach the shared public upstream), so an AST guard pins the whole writer set (`{recreate_container_with_updated_config: per_agent_only, _apply_persisted_auth_env: effective}`) and fails CI on a flipped gate *or* a third writer on any container-seeded path. Also: **set-or-clear** over `_GIT_ENV_KEYS` (a deleted `agent_git_config` row pops the whole set incl. an orphaned `GITHUB_PAT`; a `source_mode` flip clears the mode/branch pair), `GIT_SYNC_AUTO` derived as **DB flag OR baked env** (derive-only — no write-back, because "baked true / DB 0" is also exactly an owner's explicit `PUT .../git/auto-sync {enabled:false}`, and the write would cross an `OwnedAgentByName` → `AuthorizedAgentByName` privilege boundary via Start), and **correct, never introduce** on the config-drift path (the block is written only when the old container already carried `GITHUB_REPO` or a PAT resolves — otherwise startup.sh scrubs the `.git/config` credential of an agent bound via `POST /{agent}/git/initialize` and blackholes its push remote; `effective` is exempt). Tests: `tests/unit/test_ent109_git_env_seam.py` (22). See [github-sync.md](github-sync.md) → Container-rebuild env, [git-sync-health.md](git-sync-health.md). |
| 2026-07-28 | **#1816 — base-image adoption for `trinity-system`**: `check_base_image_matches` split into a 3-state `check_base_image_state` core + an unchanged boolean wrapper (`state != "drift"`); `check_full_capabilities_match` made system-aware and `recreate_container_with_updated_config` gained a keyword-only `full_capabilities` override behind one shared `helpers.is_system_agent_name()`; `_provision_folders_and_run_agent_container` gained a keyword-only `restart_policy` and the recreate now carries `unless-stopped` forward (it was silently dropped); `start_agent_internal` gained the structural AC2 gate (`is_system AND was_already_running` ⇒ `recreate_deferred="system_agent_running"`, surfaced through `routers/agents.py`). See [internal-system-agent.md](internal-system-agent.md) → Base-image adoption. |
| 2026-07-18 | **#1484 — `create_agent_internal` decomposition (no behavior change)**: the CC-187 / 945-SLOC monolith was cut into a thin orchestrator + fenced private phase-helpers (each CC<20 / <100 SLOC), reading a single orchestrator-populated `_RollbackHandles` dataclass; the `if docker_client: try/except/else` and CC-trivial gates stay inline. Signature/callers unchanged. Characterization-tests-first (`tests/unit/test_1484_create_agent_characterization.py`, 40 tests) pin the byte-identical contract. See `architecture.md` (Services → `agent_service/crud.py`, Network Topology `_create_agent_container`). The numbered "Business Logic" line references above are now stale (helper-relocated). |
| 2026-03-26 | **Line number refresh + Trinity injection removal**: Updated all line numbers across agents.py (647 lines), lifecycle.py (403 lines), crud.py (552 lines), helpers.py (467 lines), terminal.py (320 lines). Removed all `inject_trinity_meta_prompt()` references and AgentClient injection code (Issue #136). Updated startup injection order to: Credentials, Skills, Read-Only Hooks. Added documentation for bulk endpoints (context-stats :157, execution-stats :163, autonomy-status :232, slots :240), queue endpoints (queue :537, clear :546, release :555), and activity endpoints (activities :568, timeline :594). Updated delete flow for EVT-001 event subscriptions (:381) and AVATAR-002 emotion image cleanup (:410-425). |
| 2026-03-07 | **AVATAR-001: Avatar lifecycle integration**: Delete agent now cleans up avatar files. Rename agent now renames avatar file from old to new name. Get agent response enriched with `avatar_url` field from `db.get_avatar_identity()`. Added avatar file to cascading deletes list. |
| 2026-03-03 | **SUB-002: Env-var-based subscription tokens**: Subscription tokens now injected as `CLAUDE_CODE_OAUTH_TOKEN` env var at container creation/recreation, replacing the old SUB-001 post-start `.credentials.json` file injection. Removed `inject_subscription_on_start()` call and `subscription_result`/`subscription_status` from `start_agent_internal()` return dict. `check_api_key_env_matches()` now performs three-way check: subscription (must have token, no API key), platform key (must have key, no token), neither (both absent). `recreate_container_with_updated_config()` sets/removes `CLAUDE_CODE_OAUTH_TOKEN` alongside `ANTHROPIC_API_KEY`. |
| 2026-03-02 | **Subscription credential priority fix (Issue #57)**: Updated Authentication Model to reflect correct Claude Code credential priority (API key > OAuth). `check_api_key_env_matches()` now subscription-aware -- detects subscription + API key conflict and triggers container recreation to remove `ANTHROPIC_API_KEY`. `recreate_container_with_updated_config()` omits API key when subscription assigned. Updated `start_agent_internal()` code block to match current implementation (includes subscription injection step). Updated container recreation line references. |
| 2026-03-01 | **Agent Rename (RENAME-001)**: Added `PUT /api/agents/{name}/rename` endpoint (agents.py:1370-1510), `rename_agent` MCP tool (agents.ts:263-296), `renameAgent()` client method (client.ts:277-296), `db.rename_agent()` for atomic 17-table update (db/agents.py:624-780), `db.can_user_rename_agent()` permission check (db/agents.py:781-800), `container_rename()` async wrapper (docker_utils.py:82-90). Frontend: Pencil icon in AgentHeader.vue (lines 26-35), inline editing with Enter/Escape, `renameAgent()` handler in AgentDetail.vue (lines 460-494). System agents protected from rename. WebSocket `agent_renamed` event broadcast. |
| 2026-02-24 | **Async Docker Operations (DOCKER-001)**: All blocking Docker SDK calls now use async wrappers from `services/docker_utils.py`. Affected: `start_agent_internal()`, `recreate_container_with_updated_config()`, `delete_agent_endpoint()`, `stop_agent_endpoint()`. Event loop no longer blocks during Docker operations. See [async-docker-operations.md](async-docker-operations.md). |
| 2026-02-22 | **Subscription Injection on Startup (SUB-001)**: ~~Added `inject_subscription_on_start()` to startup injection order between credentials and skills.~~ *Superseded by SUB-002 (2026-03-03): subscription tokens now injected as env var at container creation, not post-start.* Updated Authentication Model section to document 3 auth methods in priority order. Added cross-reference to [subscription-management.md](subscription-management.md). |
| 2026-02-18 17:50 | **Toggle Size Consistency**: All toggles in AgentHeader.vue now use `size="sm"`: RunningStateToggle (line 41), AutonomyToggle (line 68), ReadOnlyToggle (line 77). RunningStateToggle.vue default size changed from 'md' to 'sm' (line 97). This provides visual consistency across all toggle locations (AgentHeader, Agents.vue, AgentNode.vue). |
| 2026-02-18 | **UI-001 Redesign + Tab Restructuring**: Updated AgentHeader structure (3-row layout), RunningStateToggle now at lines 38-43 in Row 1. Default tab changed from 'info' to 'tasks' (line 275). **Logs tab and Files tab removed from visibleTabs. Terminal tab repositioned after Git tab.** New tab order (lines 504-529): Tasks, Dashboard*, Schedules, Credentials, Skills, Sharing*, Permissions*, Git*, Terminal, Folders*, Public Links*, Info. |
| 2026-02-15 | **Claude Max subscription support**: Updated documentation to reflect that agents can now use Claude Max subscription for all executions (including headless). When "Authenticate in Terminal" is enabled and user logs in via `/login`, the OAuth session in `~/.claude.json` is used for scheduled tasks, MCP calls, and parallel tasks instead of requiring `ANTHROPIC_API_KEY`. |
| 2026-02-05 | **Bug fix: Orphaned credential injection loop**: Removed dead code in `crud.py:312-332` that iterated over undefined `agent_credentials` variable. This loop was left behind during CRED-002 refactor when the variable definition (lines ~183-192) was removed. Added comment explaining credentials are injected post-creation. |
| 2026-02-05 | **CRED-002 + Skill Injection on Startup**: Updated `start_agent_internal()` documentation to include full startup injection order: Trinity meta-prompt, credentials (from `.credentials.enc`), skills. Updated lifecycle.py line numbers (now 193-250). Added `check_full_capabilities_match()` to container recreation triggers. |
| 2026-02-05 | **Trinity Connect Integration**: Agent start/stop events now broadcast to filtered WebSocket `/ws/events` for external listeners. Added Trinity Connect Filtered Broadcasts section with code example and event table. Related: trinity-connect.md |
| 2026-01-26 | **UX: Unified Start/Stop Toggle**: Replaced separate Start/Stop buttons with `RunningStateToggle.vue` component. Component supports three sizes (sm/md/lg), loading spinner, dark mode, ARIA attributes. Updated AgentHeader.vue (emits `toggle` instead of `start`/`stop`), Agents.vue (uses `toggleAgentRunning()`), AgentNode.vue (new toggle in Dashboard). Added `toggleAgentRunning()` and `runningToggleLoading` state to agents.js and network.js stores. |
| 2026-01-14 | **Security Bug Fixes (HIGH)**: (1) **Missing Auth on Lifecycle Endpoints**: Changed `start_agent_endpoint`, `stop_agent_endpoint`, `get_agent_logs_endpoint` to use `AuthorizedAgentByName` dependency instead of plain `get_current_user`. This ensures users can only start/stop/view logs for agents they have access to. (2) **Container Security Consistency**: Added `RESTRICTED_CAPABILITIES` and `FULL_CAPABILITIES` constants in `lifecycle.py:31-49`. All container creation paths (`crud.py:464`, `lifecycle.py:361`, `system_agent_service.py:260`) now ALWAYS apply baseline security: `cap_drop=['ALL']`, AppArmor profile, `noexec,nosuid` on tmpfs. Previously some paths had inconsistent security settings. |
| 2026-01-12 | **Database Batch Queries (N+1 Fix)**: Added `get_all_agent_metadata()` in `db/agents.py:467-529` - single JOIN query across `agent_ownership`, `users`, `agent_git_config`, `agent_sharing` tables. Rewrote `get_accessible_agents()` in `helpers.py:83-153` to use batch query instead of 8-10 individual queries per agent. Exposed on `DatabaseManager` (`database.py:845-850`). Database queries reduced from 160-200 to 2 per request. Orphaned agents (Docker-only, no DB record) now only visible to admin. |
| 2026-01-12 | **Docker Stats Optimization**: Added `list_all_agents_fast()` function (docker_service.py:101-159) that extracts data ONLY from container labels, avoiding slow Docker operations (`container.attrs`, `container.image`, `container.stats()`). Updated `get_next_available_port()` to use fast version. Performance: `/api/agents` reduced from ~2-3s to <50ms. |
| 2025-12-31 | **Settings service and AgentClient refactoring**: (1) API key retrieval now uses `services/settings_service.py` instead of importing from `routers/settings.py`. Updated `lifecycle.py:16` and `crud.py:29`. (2) Trinity injection now uses centralized `AgentClient.inject_trinity_prompt()` from `services/agent_client.py:278-344` with built-in retry logic (max_retries=3, retry_delay=2.0s). Updated `lifecycle.py:17,44-50`. (3) Updated line numbers in crud.py (now 507 lines) and lifecycle.py (now 221 lines). |
| 2025-12-30 | **Line number verification**: Updated all line numbers after composable refactoring. Frontend lifecycle methods now in `composables/useAgentLifecycle.js`. Updated router line numbers to match current 842-line agents.py. |
| 2025-12-27 | **Service layer refactoring**: Updated all references to new modular architecture. Business logic moved from `routers/agents.py` to `services/agent_service/` modules (lifecycle.py, crud.py, helpers.py). Router reduced from 2928 to 786 lines. |
| 2025-12-19 | **Line number updates**: Updated all line number references to match current codebase. Added Phase 9.10 (agent permissions) and Phase 9.11 (shared folders) cleanup in delete flow. Updated frontend component references. |
| 2025-12-09 | **Critical Bug Fix - File Persistence**: Added checks in `startup.sh` to skip re-cloning if repo already exists. Git-sync agents check for `.git` directory; non-git-sync agents check for `.trinity-initialized` marker. Files now persist across container restarts (Pillar III compliance). |
| 2025-12-07 | **CreateAgentModal enhancements**: Added `initialTemplate` prop for pre-selection, `created` event for navigation after success. Used by Templates.vue to open modal with template pre-selected and navigate to new agent's detail page. |

---

## Agent Container Startup Flow

### Container Initialization (`docker/base-image/startup.sh`)

When an agent container starts, it follows this initialization flow:

1. **GitHub Repository Handling** (if `GITHUB_REPO` and `GITHUB_PAT` are set):
   - **Git-Sync Enabled** (`GIT_SYNC_ENABLED=true`):
     - Checks if `/home/developer/.git` directory exists (persistent volume)
     - If exists: Skips cloning, runs `git fetch origin` to sync with remote
     - If not exists: Clones full repo, creates working branch, configures git user
     - Restores infrastructure files from base image backup
   - **Git-Sync Disabled**:
     - Checks if `/home/developer/.trinity-initialized` marker exists
     - If exists: Skips cloning, preserves user files on persistent volume
     - If not exists: Shallow clones repo, copies files, creates `.trinity-initialized` marker

2. **Local Template Handling** (if `TEMPLATE_NAME` and `/template` exists):
   - Copies `.claude/`, `CLAUDE.md`, `README.md`, `resources/`, `scripts/`, `memory/`

3. **Credential File Injection** (from `/generated-creds` volume):
   - Copies `.mcp.json`, `.env`, and other generated config files

4. **Service Startup**:
   - SSH server (if `ENABLE_SSH=true` — the backend passes `false` at create since trinity-enterprise#1168; the SSH grant starts sshd on demand)
   - Agent Web Server on port 8000 (if `ENABLE_AGENT_UI=true`)

### File Persistence (Bug Fix 2025-12-09)

**Problem**: Files created by agents were lost on container restart because `startup.sh` unconditionally re-cloned repositories, overwriting all user-created files.

**Solution**: Added persistence checks before cloning:

```bash
# For git-sync agents: Check for existing .git directory
if [ -d "/home/developer/.git" ]; then
    echo "Repository already exists on persistent volume - skipping clone"
    # Just fetch from remote, don't re-clone
fi

# For non-git-sync agents: Check for initialization marker
if [ -f "/home/developer/.trinity-initialized" ]; then
    echo "Agent workspace already initialized - preserving user files"
    # Skip cloning entirely
fi
```

**Key Files**:
- `docker/base-image/startup.sh:14-124` - Repository initialization with persistence checks
- `.trinity-initialized` - Marker file created after first-time initialization
- Per-agent Docker volume `agent-{name}-workspace` mounted to `/home/developer`

**Pillar III Compliance**: Agent workspace now survives restarts as required by Deep Agency spec (Persistent Memory pillar).

---

## Related Flows

- **Upstream**: Authentication Flow (JWT required via `get_current_user`)
- **Downstream**: Agent Terminal, Credential Injection, Activity Monitoring, Trinity Injection
- **Related**: Agent Sharing (ownership and access control)
- **Related**: Git Sync (GitHub-native agents)
- **Related**: Agent Scheduling (scheduled task management)
- **Related**: Trinity Connect (`trinity-connect.md`) - Filtered event broadcast for external listeners (Added 2026-02-05)
