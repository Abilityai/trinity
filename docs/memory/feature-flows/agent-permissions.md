# Feature: Agent-to-Agent Permissions System

> **Updated**: 2026-01-23 - Verified and corrected all line numbers. Frontend refactored to use PermissionsPanel component. Router endpoints moved to lines 641-681. Database operations at lines 1070-1091.

## Revision History

| Date | Changes |
|------|---------|
| 2026-12-16 | Ending a share withdraws the edges from that person's agents to the agent (core-agent.md §9.3 FR-3); see [Agent Lifecycle Integration → Share Removal](#share-removal). |
| 2026-12-05 | trinity#4984: three more readers apply the owner bound. `GET /api/agents/permissions-edges` adds `owner_has_access` to each edge whose source the caller may manage; subscription rows carry `permission_block_reason` (agent-event-subscriptions.md); system apply refuses a new unusable edge and reports a stored one (system-manifest.md). |
| 2026-12-05 | trinity#4577: an edge is usable only while the source's owner can open the target. PUT/POST refuse a NEW target that does not exist or that the owner cannot open (stored ones are kept on PUT); the read adds `owner_has_access` per row for a caller who may manage the agent; `/reach` applies the owner bound and answers only the agent's own key or a manager; the MCP refusal names both causes. The Permissions tab disables an unusable row with the reason and flags a stored one. |
| 2026-10-15 | abilityai/trinity-enterprise#662: what an edge EXPOSES — a peer may invoke the callee's declared skills; a library-assigned one (individual or set-propagated) needs a per-skill grant. New section below. |
| 2026-10-07 | trinity-enterprise#815: `GET /api/agents/{name}/permissions?strict=true` — one tri-state Docker snapshot, 503 when Docker cannot be read (never "200, no peers"); `getPermittedAgents(name, {strict: true})` throws instead of returning `[]`. Caller: the MCP's broad `list_operator_queue`. Without the flag, unchanged. |
| 2026-02-19 | **BREAKING**: Changed default permissions to restrictive. New agents start with NO permissions (was: bidirectional with same-owner agents). Updated `grant_default_permissions()` to no-op. |
| 2026-01-23 | Verified all line numbers against implementation. Updated router endpoints (641-681), database delegation (1070-1091), frontend component references (PermissionsPanel.vue). |
| 2026-01-03 | Added `get_agent_info` MCP tool enforcement. Documented access control dependencies from `dependencies.py`. |
| 2025-12-10 | Initial implementation of Phase 9.10 agent-to-agent permissions. |

## Overview

Fine-grained permission control for agent-to-agent communication. Allows owners to specify which agents their agents can collaborate with via Trinity MCP tools (`list_agents`, `get_agent_info`, `chat_with_agent`). Enforced at the MCP server layer.

**Requirement**: 9.10 - Agent-to-Agent Collaboration Permissions
**Phase**: 9.10
**Implemented**: 2025-12-10
**Last Updated**: 2026-01-23

## User Story

As an agent owner, I want to control which other agents my agent can communicate with, so that I can prevent unintended agent collaboration and maintain security boundaries between agent workloads.

## Access Control Model

### Default Behavior (Restrictive)
When an agent is created, it starts with **NO permissions** to communicate with other agents. Owners must explicitly grant permissions via the Permissions tab in the UI.

> **Changed 2026-02-19**: Previously (Option B), new agents automatically received bidirectional permissions with all same-owner agents. This was changed to a restrictive default for better security - agents should explicitly opt-in to collaboration.

### Permission Rules
1. **Self-call**: Always allowed (agent can call itself)
2. **Permitted list**: Agent can only communicate with agents in its permission list
3. **Explicit grant required**: All permissions must be explicitly granted by owner
4. **Unidirectional**: Permissions are directional (A->B does not imply B->A)
5. **Owner bound (trinity#4577)**: an edge A->B has an effect only while A's owner can open B — the rule the backend gate and an agent key's fleet view always applied. `db.owner_can_use_edge(source, target, owner_username=None)` (and `owner_usable_targets` for a batch, a fixed number of queries) is the one answer: itself → yes; no live ownership row for the target → no; otherwise `can_user_access_agent(owner, target)` with the source's recorded owner; any read error → no. That is the use gates' form; `read_owner_bound` / `read_owner_usable_targets` give the same answer but raise `OwnerBoundUnreadable` on a read error, for the readers whose "no" would take something away (the shared-folder accessors, and the read's `owner_has_access`, which is `null` when the bound could not be read; trinity#5380). Every reader applies it: `/reach`, shared folders, event subscriptions, metric eligibility, the peer-skill warning, the prompt's collaborators line, and the Permissions tab. The bound never deletes the row (ending a share does, item 6), so a stored edge with no effect is one whose owner lost access another way (a demotion, an ownership change, an email change). A shared-folder mount already on the source's container is not torn down live for such an edge: the folder status reports `restart_required` and the next start removes it, so every text about a stored edge with no effect (the tab's flagged row, `get_agent_permissions`) adds that a shared folder already mounted from the target stays until the source restarts.
6. **An edge granted on a share ends with it**: removing a person's share on agent A removes every edge from that person's agents to A (see Share Removal below)

## Entry Points

### User Configuration (UI)
- **Component**: `src/frontend/src/components/PermissionsPanel.vue` - Dedicated permissions panel component
- **Tab Definition**: `src/frontend/src/views/AgentDetail.vue:428-431` - Tab added for owners
- **Tab Content**: `src/frontend/src/views/AgentDetail.vue:142-144` - PermissionsPanel integration

### MCP Tool Enforcement
- **list_agents**: `src/mcp-server/src/tools/agents.ts:61-74` - Filters visible agents
- **get_agent_info**: `src/mcp-server/src/tools/agents.ts:119-144` - Access control for template metadata
- **chat_with_agent**: `src/mcp-server/src/tools/chat.ts:29-100` - Blocks unauthorized calls

### Backend API
- `GET /api/agents/{name}/permissions` - List permitted agents (`?strict=true`: 503 when Docker cannot be read, trinity-enterprise#815)
- `PUT /api/agents/{name}/permissions` - Bulk set permissions
- `POST /api/agents/{name}/permissions/{target}` - Add single permission
- `DELETE /api/agents/{name}/permissions/{target}` - Remove permission

---

## Frontend Layer

### Components

#### PermissionsPanel.vue - Dedicated Component
**File**: `src/frontend/src/components/PermissionsPanel.vue` (148 lines)

The permissions UI has been refactored into a dedicated component:
- Checkbox list of all other accessible agents
- "Allow All" / "Allow None" bulk actions (lines 18-37)
- Save button with dirty state tracking (lines 65-86)
- Success/error message display (lines 80-85)

#### AgentDetail.vue Integration
**File**: `src/frontend/src/views/AgentDetail.vue`

- Tab computed: lines 428-431 (added when `agent.can_share`)
- Tab content: lines 142-144 (renders PermissionsPanel)

```vue
<!-- AgentDetail.vue:142-144 -->
<div v-if="activeTab === 'permissions' && agent.can_share">
  <PermissionsPanel :agent-name="agent.name" :agent-status="agent.status" />
</div>
```

### State Management

#### `src/frontend/src/stores/agents.js:335-350`

```javascript
// Get permissions for an agent
async getAgentPermissions(name) {
  const authStore = useAuthStore()
  const response = await axios.get(`/api/agents/${name}/permissions`, {
    headers: authStore.authHeader
  })
  return response.data
}

// Set permissions (full replacement)
async setAgentPermissions(name, permittedAgents) {
  const authStore = useAuthStore()
  const response = await axios.put(`/api/agents/${name}/permissions`,
    { permitted_agents: permittedAgents },
    { headers: authStore.authHeader }
  )
  return response.data
}
```

### Composable - Permission Methods

#### `src/frontend/src/composables/useAgentPermissions.js`

Permission methods have been refactored to a composable for reusability:

```javascript
// Load permissions from backend (useAgentPermissions.js:18-37)
const loadPermissions = async () => {
  permissionsLoading.value = true
  const response = await agentsStore.getAgentPermissions(agentRef.value.name)
  availableAgents.value = response.available_agents || []
  permissionsDirty.value = false
  permissionsLoading.value = false
}

// Save permissions to backend (useAgentPermissions.js:39-66)
const savePermissions = async () => {
  permissionsSaving.value = true
  const permittedAgentNames = availableAgents.value
    .filter(a => a.permitted)
    .map(a => a.name)
  await agentsStore.setAgentPermissions(agentRef.value.name, permittedAgentNames)
  permissionsDirty.value = false
  permissionsSaving.value = false
}

// Bulk actions (useAgentPermissions.js:68-76)
const allowAllAgents = () => {
  availableAgents.value.forEach(a => { a.permitted = true })
  permissionsDirty.value = true
}

const allowNoAgents = () => {
  availableAgents.value.forEach(a => { a.permitted = false })
  permissionsDirty.value = true
}
```

---

## Backend Layer

### Architecture (Post-Refactoring)

The permissions feature uses a **thin router + service layer** architecture:

| Layer | File | Purpose |
|-------|------|---------|
| Router | `src/backend/routers/agent_files.py` | Endpoint definitions |
| Service | `src/backend/services/agent_service/permissions.py` (169 lines) | Permission business logic |
| Dependencies | `src/backend/dependencies.py:158-267` | Access control dependencies |

### Access Control Dependencies

**File**: `src/backend/dependencies.py:158-267`

The backend provides reusable FastAPI dependencies for access control. These are used by several routers (schedules, public_links, git, sharing) and can be adopted by permission endpoints for consistency.

#### Type Aliases

| Type Alias | Dependency | Use Case |
|------------|------------|----------|
| `AuthorizedAgent` | `get_authorized_agent()` | Read access via `{name}` path param |
| `OwnedAgent` | `get_owned_agent()` | Owner access via `{name}` path param |
| `AuthorizedAgentByName` | `get_authorized_agent_by_name()` | Read access via `{agent_name}` path param |
| `OwnedAgentByName` | `get_owned_agent_by_name()` | Owner access via `{agent_name}` path param |
| `CurrentUser` | `get_current_user()` | Authenticated user info |

#### Dependency Pattern Benefits

Using these dependencies instead of inline `db.can_user_access_agent()` calls provides:
- **Enumeration-safe uniform 404 (#186)**: all four helpers return a single `404 "Agent not found"` for BOTH a non-existent AND an inaccessible/unowned agent (previously a 404-then-403 split that leaked existence). Existence and access are evaluated before branching so timing is equal; `_enforce_connector_scope` still runs first (connector keys → 403). See architecture Invariant #8.
- **OpenAPI schema visibility**: Authorization requirements shown in API docs
- **Automatic enforcement**: New endpoints automatically get proper authorization

For **router** sites where the agent name is derived from a resolved resource or the gate is composite (a path-dependency can't reach), INV-8 (#1310) adds the imperative-guard family in `dependencies.py` — `assert_admin` / `assert_agent_access` / `assert_agent_owner` / `assert_owns_or_admin` / `assert_owns` (all raise **403**, access-first; the agent-name ones run `_enforce_connector_scope` first). The **service-layer** inline checks shown below (`services/agent_service/permissions.py`) are outside that router refactor and unchanged. See [role-model.md](role-model.md) §1b.

#### Example: Dependency-based Pattern (recommended)

```python
# schedules.py uses this pattern
@router.get("/{name}/schedules")
async def list_agent_schedules(name: AuthorizedAgent):  # Access check in dependency
    return await list_schedules_logic(name)
```

#### Current: Inline Pattern (permissions endpoints)

```python
# Current permissions endpoints still use inline checks in service layer
@router.get("/{agent_name}/permissions")
async def get_agent_permissions(
    agent_name: str,
    current_user: User = Depends(get_current_user)
):
    return await get_agent_permissions_logic(agent_name, current_user)
    # Access check happens inside get_agent_permissions_logic()
```

### Endpoint: GET /api/agents/{name}/permissions

**Router**: `src/backend/routers/agent_files.py`
**Service**: `src/backend/services/agent_service/permissions.py:18-66`

```python
# Router (agent_files.py)
@router.get("/{agent_name}/permissions")
async def get_agent_permissions(
    agent_name: str,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Get permissions for an agent."""
    return await get_agent_permissions_logic(agent_name, current_user)
```

```python
# Service (permissions.py:18-66) - Inline access check
async def get_agent_permissions_logic(agent_name: str, current_user: User) -> dict:
    """Get permissions for an agent."""
    if not db.can_user_access_agent(current_user.username, agent_name):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")

    # Get permitted agents
    permitted_list = db.get_permitted_agents(agent_name)

    # Get all accessible agents for UI
    accessible_agents = get_accessible_agents(current_user)

    # Build response with permission status
    available_agents = []
    for agent in accessible_agents:
        if agent["name"] != agent_name:  # Skip self
            available_agents.append({
                "name": agent["name"],
                "status": agent["status"],
                "type": agent.get("type", ""),
                "permitted": agent["name"] in permitted_list
            })

    return {
        "source_agent": agent_name,
        "permitted_agents": [a for a in available_agents if a["permitted"]],
        "available_agents": available_agents
    }
```

**Strict mode (trinity-enterprise#815).** `?strict=true` (router `agent_files.py:285-295`) routes to `_strict_permissions` (`permissions.py:76`). The lenient path reads Docker twice through helpers that swallow faults: `get_agent_container` turns an error into a 404, and `get_accessible_agents` → `list_all_agents_fast` turns one into an empty fleet, so a Docker fault reads as "200, no peers". Strict mode reads `agent_container_states()` ONCE: `None` (Docker unreadable) is a **503**, an agent missing from the snapshot is a 404, and the permitted and available peers both come from that one snapshot plus the same DB visibility rules (admin sees every container, orphans included; otherwise owned or shared). Its entries are `{name, status, permitted}` (no `type`). The access check (403) runs first, as before. Without the flag the behaviour is unchanged (the frontend and the lenient MCP callers). Its caller is the MCP's broad `list_operator_queue` under an agent-scoped key (`client.ts getPermittedAgents(name, {strict: true})`), which must not mistake a fault for "no peers" when it decides whether the queue page is complete — see [operating-room.md](operating-room.md).

### Endpoint: PUT /api/agents/{name}/permissions

**Router**: `src/backend/routers/agent_files.py`
**Service**: `src/backend/services/agent_service/permissions.py:69-106`

```python
# Service (permissions.py:69-106) - Inline access check
async def set_agent_permissions_logic(
    agent_name: str,
    body: dict,
    current_user: User,
    request: Request
) -> dict:
    """Set permissions for an agent (full replacement)."""
    # Only owner or admin (inline check - could use OwnedAgentByName dependency)
    if not db.can_user_share_agent(current_user.username, agent_name):
        raise HTTPException(status_code=403, detail="Only the owner can modify agent permissions")

    permitted_agents = body.get("permitted_agents", [])

    # Validate all targets exist and are accessible
    for target in permitted_agents:
        if not db.can_user_access_agent(current_user.username, target):
            raise HTTPException(status_code=400, detail=f"Agent '{target}' does not exist or is not accessible")

    # Set permissions (replaces all existing)
    db.set_agent_permissions(agent_name, permitted_agents, current_user.username)

    return {"status": "updated", "permitted_count": len(permitted_agents)}
```

**Write validation (trinity#4577).** After the caller check above (unchanged, so a caller who cannot see a target still gets the one uniform text), each target NOT already stored must exist and pass the owner bound: a missing one gets the same `"Agent '<t>' does not exist or is not accessible"`, an existing one the owner cannot open gets `"Agent '<t>' can't be permitted: the owner of '<s>' has no access to it, so the permission would have no effect. Share '<t>' with them first."` (reachable only once the caller can see the target). Targets already stored are kept even if unusable — PUT is a full replacement, and a Save that changes something else must not fail on an edge that lost its effect later. Nothing is written on a 400. **POST** runs caller access → self → existence and the owner bound, and refuses whether or not the edge already exists.

**Read field (trinity#4577).** For a caller who may manage the agent (`can_user_share_agent` + `agent_may_reach(manage=True)`: the owner, an admin, or the agent's own key), every row of the lenient and strict reads carries `owner_has_access: bool` — whether the agent's RECORDED owner can open that row's agent (one batch read, after the row filtering). Anyone else (a shared viewer) gets no such key. `permitted` still means "stored".

**Bulk edge read (trinity#4984).** `GET /api/agents/permissions-edges` (`agent_service/permissions.py::get_permission_edges_logic`) returns the edges between agents the caller can access (#359) and adds `owner_has_access: bool` to each edge whose SOURCE the caller may manage — the same gate and meaning as the read field above. "May manage" is `_may_manage`'s rule read in one batch for a person (`agents_caller_may_manage`: one user read and one owner read, not one per source); an agent key asks `_may_manage` per source. The bound is asked once per distinct source owner (`owner_usable_targets(_OWNER_PROBE_SOURCE, ..., owner_username=owner)`, a source name no agent can have, so no real source's "itself: yes" answer leaks into a sibling's edge), so the query count does not grow with the edges; a failed bound read marks that owner's edges false. Any other edge keeps exactly `{source, target}`. A failed owner read marks nothing for a non-admin (the audience is unknown) and marks an admin's edges false (fails closed, like the helper). No view draws these edges since the dashboard graph was removed (#1689); the API is the reader.

**`GET /api/agents/{name}/reach/{target}` (trinity#4577).** Answered only for the agent's own key or a caller who may manage it; anyone else gets the existing 403 before the target is looked at (a shared viewer would otherwise learn what the owner can open). `reachable` is the edge or the spawn record AND the owner bound — for the agent's own key bounded by the KEY's user (what `get_authorized_agent` checks for that key; it differs from the recorded owner only across an ownership transfer whose key was not re-minted), for a manager by the recorded owner.

### Endpoint: POST /api/agents/{name}/permissions/{target}

**Router**: `src/backend/routers/agent_files.py`
**Service**: `src/backend/services/agent_service/permissions.py:109-141`

Adds a single permission. Returns `{status: "added"}` or `{status: "already_exists"}`.

### Endpoint: DELETE /api/agents/{name}/permissions/{target}

**Router**: `src/backend/routers/agent_files.py`
**Service**: `src/backend/services/agent_service/permissions.py:144-168`

Removes a single permission. Returns `{status: "removed"}` or `{status: "not_found"}`.

---

## What an Edge Exposes — Declared Skills by Default (abilityai/trinity-enterprise#662)

The edge decides *whether* the caller reaches the target; this decides *what* it may invoke there. **A peer may run what an agent declares; what an admin assigned needs a grant.**

```
peer agent B ──/task, /chat, fan-out, event──▶ backend
   admission seam (dispatch_admission_service / chat_execution_service /task)
   or execute_task backstop (task_execution_service._skill_gate_backstop)
        └─▶ skill_gate_service.enforce(agent=A, requester, request_text, context_text)
              └─▶ peer_skill_policy.enforce          ◀── runs FIRST, gated or not
                    peer_of(A, requester)            → None for A itself, people, schedules,
                                                       connectors, trinity-system → proceed
                    _spawned(B, A)                   → B spawned A with its current key → proceed
                                                       (parent → child only; ent#629 relation)
                    library_assigned(A)              ← db.get_agent_skills(A), minus #2914 `conflict` rows
                    granted_peer_skills(B, A)        ← agent_peer_skill_grants
                    find_gated_invocations(text, library − granted)
                       hit  → audit `peer_skill_refused` + SkillGateRefused(403, skill_not_granted)
                       read failure → SkillGateRefused(503, peer_surface_unavailable)
              └─▶ (then the ent#751 gate map, unchanged)
```

- The backstop used to return as soon as the gate map was empty; it now goes on to `enforce` whenever the agent holds a library skill (`peer_skill_policy.has_library_skills`, which answers True on a read failure so the refusal is named).
- The refusal is the skill gate's `SkillGateRefused`, so `error_handlers.skill_gate_error` maps it (`X-Trinity-Error-Code: skill_not_granted`) and the MCP client's `isGateResult` already renders it as a named refusal on `chat_with_agent` / `fan_out`.

**Grant surface** (`routers/agent_files.py`, beside the edge routes; `services/peer_skill_policy.py`; `db/peer_skill_grants.py`):

| Endpoint | Gate | Behaviour |
|---|---|---|
| `GET /api/agents/{caller}/peer-skills` | `AuthorizedAgentByName` | per permitted target the viewer may open (and an agent key may reach): library skills, `granted` + who/when, `individual`, `assigned_by`, `not_granted` count — also the upgrade report |
| `PUT /api/agents/{caller}/peer-skills/{target}/{skill}` | `require_admin` + `reject_non_interactive_principal` | grant; 422 `skill_not_assigned` / `self_grant` / `system_agent_not_grantable`, 404 unknown agent; returns `consent` |
| `DELETE …/peer-skills/{target}/{skill}` | same | revoke; always allowed |
| `GET /api/skills/peer-grants/drift` | `require_admin` | the honest upgrade: (caller, target, skill) pairs USED in the last 30 days (execution ledger × gate matcher, plus in-container refusals from the audit log — selected by endpoint in the query, callers that can still reach the target only — ent#925) and now refused; `uses`, `last_used_at` |
| `GET /api/agents/{name}/peer-skills/enforcement` | `AuthorizedAgentByName`; answered only for a person who may manage the agent's skills (`is_person_principal` + `can_manage_agent_skills`), nulls otherwise | ent#925: `reachable` (`peer_skill_policy.could_reach` over `peer_sources` — an inbound edge, or an enabled subscription whose edge delivery would still honour, lacks a grant for one of its library skills; not itself, `trinity-system` or its spawner) and `hook` (`skill_gate_map_service.hook_status`, one `/health` read, only when reachable) |

A grant goes with its edge: `db/permissions.py` `remove_permission` / `set_permissions` delete the grants on the edges they drop. Settings → Agents shows `PeerSkillDriftNotice.vue` (Grant per pair) while the report is non-empty; the per-agent list shows `last_used_at` and marks a spawned target (no grant needed).

**Who asked** (ent#925): `peer_skill_policy.requesting_agent` — the agent of an agent-scoped key that made the request first (`db.get_agent_name_for_agent_key`, active or not), then the stamped source agent. `enforce` reads it whenever the requester is an agent OR carries a key, so a fan-out sent without `X-Source-Agent` (stamped with the callee itself) and an A2A call made with an agent key are a peer's.

**In-container (ent#925)**: a peer that asks in prose never names the skill, so the skill a peer's run LOADS is checked at load. The ent#752 hook already asks `POST /api/skill-gate/check` for every `Skill` load and subagent preload; `skill_gate_service.check_invocation` runs `_peer_verdict` before the gate logic:

```
check_invocation(agent, via, invoked, names, resolved, subagent, execution_id)
  read_gates + _heal_marker                       (unchanged; 503 only for the gate map)
  _peer_verdict  — no run / "manual" → skip (the agent's own session)
    no library skill on the agent → stop (one read; the common case)
    row = db.get_execution_requester(run)         (one read for every id)
    caller = peer_skill_policy.run_requester(agent, row)
             row must be this agent's, ANY status; key's agent first, then source_agent_name
    refused, unsure = peer_skill_policy.check_load(agent, caller, names, invoked, resolved,
                                                   triggered_by=row.triggered_by)
             library ∩ names (casefold) → spawned? (strict) → minus grants (exact name)
             grants = granted_skills(caller, agent, triggered_by): a registered run-grant
                      provider's answer for a run of its trigger, else the peer grants
             resolved=False + some ungranted library skill → "could not tell"
    SQLAlchemyError anywhere above → log, peer rule silent (fail OPEN); other errors propagate
    refusal → audit_in_container_refusal (throttled per run+skills, 20 per callee×caller / 10 min)
            → {"allowed": false, "gated": false, "message": peer_hook_refusal_text(...)}
  gate logic (unchanged, with its own reads — never this fail-open one)
```

**Run grants (ent#1891)**: `peer_skill_policy.register_run_grant_provider(trigger, provider)` lets a module answer who may load which skills on a run whose `triggered_by` is `trigger` (one only the platform writes). `granted_skills` asks it for such a run, in place of `db.granted_peer_skills`, at dispatch (`enforce`, which now receives the producer's `triggered_by` from `skill_gate_service.enforce`) and at load (`check_load`, from the row's own label; the script lane's `check_gate` too). A provider answering None has no say about that agent, and the peer grants apply. A raising provider takes each lane's existing rule: load fails open on a database error and propagates anything else; dispatch refuses a known peer 503; the script lane refuses.

The hook relays `message` to the model on exit 2 — no `docker/base-image/` change. Limits that stay the gateway's: a `/name` prompt expansion (no tool call), runtimes without the hook, a nested CLI, work the callee sends itself from a peer turn, room turns.

**Frontend**: `PermissionsPanel.vue` renders `PeerSkillGrants.vue` under the edge list (store `getAgentPeerSkills` / `setAgentPeerSkillGrant`); an admin gets one `BaseToggle` per skill, everyone else a Granted / Not granted badge. It reloads after **Save Permissions**. Under it, `PeerSkillEnforcementLine.vue` (store `getAgentPeerSkillEnforcement`) shows one warning line — the Skills tab's treatment, worded for inbound callers — when `reachable` and the hook state is not `ok`/`unknown`; it reloads on agent change and on start/stop, and a failed read shows nothing.

**Tests**: `tests/unit/test_ent662_peer_skill_surface.py`, `tests/unit/test_ent925_peer_skill_in_container.py`, `tests/unit/test_ent1891_run_grant_provider.py`, `tests/unit/test_ent925_peer_skill_enforcement_route.py`, `src/frontend/tests/unit/peerSkillGrants.spec.js`, `src/frontend/tests/unit/peerSkillEnforcementLine.spec.js`, `src/mcp-server/src/tools/skills.test.ts` (`peer_needs_grant`).

---

## Data Layer

### Database Table

**File**: `src/backend/database.py:501-509`

```sql
CREATE TABLE IF NOT EXISTS agent_permissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_agent TEXT NOT NULL,
    target_agent TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    created_by TEXT NOT NULL,
    UNIQUE(source_agent, target_agent)
)
```

**Indexes** (`src/backend/database.py:637-638`):
```sql
CREATE INDEX IF NOT EXISTS idx_permissions_source ON agent_permissions(source_agent)
CREATE INDEX IF NOT EXISTS idx_permissions_target ON agent_permissions(target_agent)
```

### Database Operations

**File**: `src/backend/db/permissions.py`

#### PermissionOperations Class

| Method | Line | Description |
|--------|------|-------------|
| `get_permitted_agents(source)` | 39-52 | Returns list of target agent names |
| `get_permission_details(source)` | 54-68 | Returns full AgentPermission objects |
| `is_permitted(source, target)` | 70-82 | Boolean permission check |
| `add_permission(source, target, by)` | 84-110 | Add single permission (idempotent) |
| `remove_permission(source, target)` | 112-125 | Remove single permission |
| `set_permissions(source, targets, by)` | 127-155 | Full replacement (delete + insert) |
| `delete_agent_permissions(agent)` | 157-180 | Cleanup when agent deleted |
| `grant_default_permissions(agent, owner)` | 182-198 | No-op (restrictive default, returns 0) |

### Database Manager Delegation

**File**: `src/backend/database.py:1070-1091`

```python
def get_permitted_agents(self, source_agent: str):
    return self._permission_ops.get_permitted_agents(source_agent)

def is_agent_permitted(self, source_agent: str, target_agent: str):
    return self._permission_ops.is_permitted(source_agent, target_agent)

def set_agent_permissions(self, source_agent: str, target_agents: list, created_by: str):
    return self._permission_ops.set_permissions(source_agent, target_agents, created_by)

def delete_agent_permissions(self, agent_name: str):
    return self._permission_ops.delete_agent_permissions(agent_name)

def grant_default_permissions(self, agent_name: str, owner_username: str):
    return self._permission_ops.grant_default_permissions(agent_name, owner_username)
```

---

## MCP Server Layer (Enforcement)

### TrinityClient Methods

**File**: `src/mcp-server/src/client.ts:211-228`

```typescript
// Get permitted agents for a source agent
async getPermittedAgents(sourceAgent: string): Promise<string[]> {
  try {
    const response = await this.request<{ permitted_agents: Array<{ name: string }> }>(
      "GET",
      `/api/agents/${encodeURIComponent(sourceAgent)}/permissions`
    );
    return response.permitted_agents.map((a) => a.name);
  } catch {
    return [];
  }
}

// trinity-enterprise#815: getPermittedAgents(sourceAgent, { strict: true }) calls
// `/permissions?strict=true` and THROWS on any failure (a 503 included) instead of
// returning [] — used by the broad list_operator_queue only.

// Check if source is permitted to call target
async isAgentPermitted(sourceAgent: string, targetAgent: string): Promise<boolean> {
  const permitted = await this.getPermittedAgents(sourceAgent);
  return permitted.includes(targetAgent);
}
```

### list_agents Filtering

**File**: `src/mcp-server/src/tools/agents.ts:61-74`

```typescript
// Phase 9.10: Filter agents for agent-scoped keys
if (authContext?.scope === "agent" && authContext?.agentName) {
  const callerAgentName = authContext.agentName;
  const permittedAgents = await apiClient.getPermittedAgents(callerAgentName);

  // Include self and permitted agents
  const allowedNames = new Set([callerAgentName, ...permittedAgents]);
  const filteredAgents = agents.filter((a: { name: string }) => allowedNames.has(a.name));

  console.log(`[list_agents] Agent '${callerAgentName}' filtered: ${filteredAgents.length}/${agents.length} agents visible`);

  return JSON.stringify(filteredAgents, null, 2);
}
```

### chat_with_agent Permission Check

**Files**: `src/mcp-server/src/access.ts` (`checkAgentEdge` — the canonical agent-scope gate, ent#628) and `src/mcp-server/src/tools/chat.ts` (`checkAgentAccess` — the chat family's wrapper, which keeps the user-scope rule)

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

> **Enumeration-safety (#186):** for user-scoped keys the denial branch returns a
> single **uniform reason** — `"Agent '<name>' not found or not accessible"` — for
> BOTH a non-existent target and an existing-but-inaccessible one, and it **no
> longer interpolates the owner username** (the old `"…is owned by '<owner>' (not
> shared)…"` string leaked an owner identity to any user-scoped caller). This
> mirrors the backend dependency family's uniform-404 collapse (architecture
> Invariant #8). Consumer tools adjusted for the backend 403→404 flip:
> `reports.ts`/`messages.ts` treat the dep's 404 as not-authorized; `nevermined.ts`
> reports `configured:false` for an inaccessible agent (enumeration-safe).

---

## Agent Container Layer

### CLAUDE.md Injection

**File**: `docker/base-image/agent_server/routers/trinity.py` (around line 102-112)

When Trinity is injected into an agent, the CLAUDE.md file is updated with an "Agent Collaboration" section:

```markdown
### Agent Collaboration

You can collaborate with other agents using the Trinity MCP tools:

- `mcp__trinity__list_agents()` - See agents you can communicate with
- `mcp__trinity__chat_with_agent(agent_name, message)` - Delegate tasks to other agents

**Note**: You can only communicate with agents you have been granted permission to access.
Use `list_agents` to discover your available collaborators.
```

---

## Agent Lifecycle Integration

### Agent Creation

**File**: `src/backend/services/agent_service/crud.py:471-477`

```python
# Phase 9.10: Default permissions (restrictive - no auto-grant)
# The method is called for consistency but returns 0 (no permissions granted)
try:
    permissions_count = db.grant_default_permissions(config.name, current_user.username)
    if permissions_count > 0:
        logger.info(f"Granted {permissions_count} default permissions for agent {config.name}")
except Exception as e:
    logger.warning(f"Failed to grant default permissions for {config.name}: {e}")
```

> **Note**: As of 2026-02-19, `grant_default_permissions()` returns 0 (restrictive default). The call is kept for API compatibility. Owners must configure permissions via the UI.

### Share Removal

**File**: `src/backend/db/agent_settings/sharing.py` (`unshare_agent_withdrawing_edges`)

A person who holds a share on agent A may grant their own agent B the edge B → A (the edge needs owner on B and access on A). When the share is removed — `DELETE /api/agents/{name}/share/{email}` or `POST /api/agents/{name}/clients/revoke` — the same transaction deletes every edge `X → A` whose source X that account owns (soft-deleted agents included), with the per-skill grants on those edges, unless the account still opens A (its owner, or an admin). The routes' audit rows carry `withdrawn_edges`. Every reader of the edge then answers no (calls, `/reach`, event delivery, metric reads, shared-folder mounts), and a running consumer of A's shared folder is rebuilt without the mount at its first idle moment (`agent-shared-folders.md` → Permission Integration). Sharing A again does not restore the edges. `db.unshare_agent` keeps its boolean answer and withdraws too.

### Agent Deletion

**File**: `src/backend/routers/agents.py` (delete_agent_endpoint)

```python
# Delete agent permissions
try:
    db.delete_agent_permissions(agent_name)
except Exception as e:
    logger.warning(f"Failed to delete permissions for agent {agent_name}: {e}")
```

---

## Side Effects

### Audit Logging

Events logged to audit service:

| Event Type | Action | Details |
|------------|--------|---------|
| `agent_permissions` | `set_permissions` | `{permitted_count: N}` |
| `agent_permissions` | `add_permission` | `{target_agent: name}` |
| `agent_permissions` | `remove_permission` | `{target_agent: name}` |

### MCP Console Logging

```
[list_agents] Agent 'agent-a' filtered: 3/10 agents visible
[Agent Collaboration] agent-a -> agent-b
[Access Denied] agent-a -> agent-c: Permission denied: Agent 'agent-a' is not permitted to communicate with 'agent-c'. Ask an operator to check this agent's permission to call 'agent-c' and its owner's access to 'agent-c'. A missing agent and one you cannot reach get the same answer.
```

---

## Error Handling

| Error Case | HTTP Status | Message |
|------------|-------------|---------|
| Agent not found OR inaccessible (dep family, #186) | 404 | "Agent not found" — uniform for non-existent AND inaccessible/unowned |
| Not owner (modify, inline access-first check) | 403 | "Only the owner can modify agent permissions" |
| Self-permission | 400 | "Agent cannot be permitted to call itself" |
| New target missing (PUT / POST, after the caller check) | 400 | "Agent '<t>' does not exist or is not accessible" / "Target agent '<t>' does not exist or is not accessible" — the caller-check text, so no oracle |
| New target the agent's owner cannot open (trinity#4577) | 400 | "Agent '<t>' can't be permitted: the owner of '<s>' has no access to it, so the permission would have no effect. Share '<t>' with them first." |
| `/reach` asked by someone other than the agent's own key or a manager | 403 | "You don't have permission to access this agent" |
| MCP access denied (user-scoped, #186) | 200* | JSON `{error, reason: "Agent '<name>' not found or not accessible"}` — uniform, no owner username |
| MCP permission denied (agent-scoped) | 200* | JSON with `{error: "Access denied", reason: "…not permitted… Ask an operator to check this agent's permission to call '<t>' and its owner's access to '<t>'. A missing agent and one you cannot reach get the same answer."}` — the same whether `/reach` said no or failed |

*MCP tools return error in response body, not HTTP status

> **Contract (#186):** an agent-access handler is *self-uniform* — never a 404
> existence check followed by a 403 access check in the same function. The
> dependency family returns uniform **404**; access-first inline handlers stay
> uniform **403**. Do not reintroduce a 404-then-403 split.

---

## Security Considerations

1. **Authorization**: Only agent owners (or admins) can modify permissions
2. **Validation**: All target agents must be accessible to the user setting permissions; a new target must also exist and be one the agent's owner can open (trinity#4577)
3. **No self-permission**: Agents cannot grant themselves permission to call themselves
4. **Cascading delete**: When an agent is deleted, all related permissions are removed
5. **MCP enforcement**: Permissions checked at MCP server, not just UI
6. **Audit trail**: All permission changes logged

---

## Testing

### Automated Tests

**File**: `tests/test_agent_permissions.py` (16 tests, all passing)

**Journey**: `tests/journeys/test_j10_agent_calls_agent_journey.py` (J10, #2349) asserts the MCP-layer enforcement end to end with a real agent-scoped key — `list_agents` = self ∪ permitted, `chat_with_agent`/`fan_out` refused without an edge and admitted with one, and the delete cascade read back from the source agent's own permission list. `run_agent_loop` is refused without an edge too (trinity-enterprise#628): the MCP server gates it at registration through `src/mcp-server/src/access.ts` — `TOOL_ACCESS_POLICY` declares how every tool treats an agent target, `server.ts` refuses to register a tool without a row, and `enforce` rows run `checkAgentEdge` before the tool executes; the loop-id tools resolve the loop's agent first and answer a compound `not found or not accessible` on denial. The backend holds the same line one hop down (trinity-enterprise#629): every per-agent REST route narrows an agent key to itself, its edge targets and the agents it spawned — owner-level routes to itself and its spawned agents — through `dependencies.agent_may_reach` under the four path helpers, the two imperative helpers and every inline access check (`tests/unit/test_ent629_agent_reach.py`).

| Test Class | Tests | Coverage |
|------------|-------|----------|
| `TestGetPermissions` | 3 | GET endpoint, response structure, field validation |
| `TestSetPermissions` | 3 | Bulk set, empty list, edge cases |
| `TestAddPermission` | 4 | Add single permission, idempotency, self/nonexistent |
| `TestRemovePermission` | 2 | Remove permission, nonexistent handling |
| `TestDefaultPermissions` | 1 | New agent gets bidirectional permissions |
| `TestPermissionCascadeDelete` | 1 | Permissions removed when agent deleted |
| `TestPermissionAuthorization` | 2 | Unauthenticated access rejected |

**Run tests**:
```bash
cd tests
source .venv/bin/activate
python -m pytest test_agent_permissions.py -v
```

### Manual Test Steps

**Prerequisites**:
- Trinity platform running (`./scripts/deploy/start.sh`)
- At least 2 agents created by same user

1. **View Permissions Tab**
   - Action: Navigate to Agent Detail > Permissions tab
   - Expected: List of other agents with checkboxes
   - Verify: Badge shows count of permitted agents

2. **Grant Permission**
   - Action: Check checkbox for another agent, click Save
   - Expected: "Permissions saved" message
   - Verify: Agent can now call `list_agents` and see the target

3. **Revoke Permission**
   - Action: Uncheck checkbox, click Save
   - Expected: "Permissions saved" message
   - Verify: Agent's `list_agents` no longer shows the target

4. **MCP Enforcement**
   - Action: Agent calls `chat_with_agent(non_permitted_agent, "hello")`
   - Expected: Error response with "Permission denied"
   - Verify: Target agent does not receive message

5. **Bulk Actions**
   - Action: Click "Allow All", then "Allow None"
   - Expected: All checkboxes toggle, dirty state shown
   - Verify: Save reflects the bulk change

6. **Restrictive Default on Create**
   - Action: Create new agent
   - Expected: No permissions granted (restrictive default)
   - Verify: Check database `agent_permissions` table has no entries for new agent

### Edge Cases
- Agent with no other agents (empty list shown)
- Deleting permitted agent (cascade delete works)
- Non-owner trying to modify permissions (403)

### Status: ✅ API Tests Passing (16/16)

---

## Related Flows

| Flow | Relationship |
|------|--------------|
| [agent-to-agent-collaboration.md](agent-to-agent-collaboration.md) | **Upstream** - Permission system gates collaboration |
| [agent-lifecycle.md](agent-lifecycle.md) | **Lifecycle** - Permissions granted on create, deleted on delete |
| [mcp-orchestration.md](mcp-orchestration.md) | **Enforcement** - MCP tools check permissions |
| [agent-sharing.md](agent-sharing.md) | **Related** - Sharing controls user access, permissions control agent access |
