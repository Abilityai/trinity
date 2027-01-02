# Feature: Agent Shared Folders

## Revision History

| Date | Changes |
|------|---------|
| 2025-12-13 | Initial implementation (Requirement 9.11) |
| 2025-12-27 | Refactored to service layer architecture |
| 2025-12-30 | Verified line numbers |
| 2026-01-23 | **Bug Fix**: Template `shared_folders` config now extracted during local template processing and persisted to DB before container creation. Fixed issue where agents created from templates with shared_folders config would not have volumes mounted on first creation. |
| 2026-12-16 | **Access follows authority** (core-agent.md §9.3 FR-1–FR-4): a consume mount's mode follows the consumer owner's live authority on the source (`rw` owner/admin, `ro` share, none otherwise); the drift check compares the mode; ending a share withdraws the edges from that person's agents; a leader-leased sweep rebuilds a running consumer whose share has ended (its owner can no longer open the source and the edge is gone) at its first idle moment. See [Permission Integration](#permission-integration). |

## Overview

File-based collaboration between agents via shared Docker volumes. Agents can expose a shared folder that other permitted agents can mount, enabling asynchronous file exchange between agents.

## Requirement Reference

- **Requirement**: 9.11 Agent Shared Folders
- **Status**: Implemented 2025-12-13
- **Pillar**: III (Persistent Memory) + II (Hierarchical Delegation)

## User Story

As an operator, I want agents to share files with each other so that an orchestrator agent can pass documents, data files, or artifacts to worker agents without going through the chat interface.

## Entry Points

- **UI**: `src/frontend/src/views/AgentDetail.vue:444-446` - Shared Folders tab (visible to owners, via `can_share`)
- **API**: `GET/PUT /api/agents/{name}/folders`
- **API**: `GET /api/agents/{name}/folders/available`
- **API**: `GET /api/agents/{name}/folders/consumers`

---

## Frontend Layer

### Components

- `AgentDetail.vue:444-446` - Folders tab added to navigation when `agent.can_share` is true
- `AgentDetail.vue:162-165` - Shared Folders tab content render with FoldersPanel
- `FoldersPanel.vue` - Complete folder configuration UI (239 lines)

### FoldersPanel.vue Features

1. **Configuration Toggles**:
   - Expose Shared Folder toggle (lines 43-67) - Creates shared volume
   - Mount Shared Folders toggle (lines 69-93) - Mounts permitted agent volumes

2. **Exposed Folder Info** (when expose_enabled):
   - Volume name display
   - Path display (`/home/developer/shared-out`)
   - Consumers list (agents that will mount this folder)

3. **Consumed Folders** (when consume_enabled):
   - List of mounted folders with mount status
   - Available folders from permitted agents
   - Pending/mounted status indicators

4. **Restart Required Banner**:
   - Lines 23-36 in FoldersPanel.vue
   - Shown when config changed but agent not restarted

5. **How It Works** Help Section:
   - Lines 193-214 in FoldersPanel.vue

### State Management

- `stores/agents.js:641` - `getAgentFolders(name)` - Fetch folder config
- `stores/agents.js:649` - `updateAgentFolders(name, config)` - Update config
- `stores/agents.js:657` - `getAvailableFolders(name)` - List mountable folders
- `stores/agents.js:665` - `getFolderConsumers(name)` - List agents that will mount

### API Calls

```javascript
// Get folder configuration
await axios.get(`/api/agents/${name}/folders`)

// Update folder configuration
await axios.put(`/api/agents/${name}/folders`, {
  expose_enabled: true,  // optional
  consume_enabled: true  // optional
})

// Get available folders to mount
await axios.get(`/api/agents/${name}/folders/available`)

// Get agents that will mount this folder
await axios.get(`/api/agents/${name}/folders/consumers`)
```

---

## Backend Layer

### Architecture (Service Layer)

The shared folders feature uses a **thin router + service layer** architecture:

| Layer | File | Purpose |
|-------|------|---------|
| Router | `src/backend/routers/agent_files.py` | Endpoint definitions |
| Service | `src/backend/services/agent_service/folders.py` (218 lines) | Folder business logic |

### Endpoints

| Method | Path | Router Line | Service Function |
|--------|------|-------------|------------------|
| GET | `/api/agents/{name}/folders` | 702-709 | `get_agent_folders_logic()` |
| PUT | `/api/agents/{name}/folders` | 712-720 | `update_agent_folders_logic()` |
| GET | `/api/agents/{name}/folders/available` | 723-730 | `get_available_shared_folders_logic()` |
| GET | `/api/agents/{name}/folders/consumers` | 733-740 | `get_folder_consumers_logic()` |

### Request/Response Models

```python
# GET /api/agents/{name}/folders response
{
  "agent_name": "agent-a",
  "expose_enabled": true,
  "consume_enabled": false,
  "exposed_volume": "agent-agent-a-shared",
  "exposed_path": "/home/developer/shared-out",
  "consumed_folders": [
    {
      "source_agent": "agent-b",
      "mount_path": "/home/developer/shared-in/agent-b",
      "access_mode": "rw",          # the mode the rule gives (§9.3 FR-1)
      "currently_mounted": true,     # mounted in the running container, any mode
      "mode_differs": false          # mounted with the other mode until the next start
    }
  ],
  "restart_required": false,
  "status": "running"
}

# PUT /api/agents/{name}/folders request
{
  "expose_enabled": true,  // optional
  "consume_enabled": true  // optional
}

# PUT /api/agents/{name}/folders response
{
  "status": "updated",
  "agent_name": "agent-a",
  "expose_enabled": true,
  "consume_enabled": false,
  "restart_required": true,
  "message": "Configuration updated. Restart the agent to apply changes."
}

# GET /api/agents/{name}/folders/available response
{
  "agent_name": "agent-b",
  "available_folders": [
    {
      "source_agent": "agent-a",
      "volume_name": "agent-agent-a-shared",
      "mount_path": "/home/developer/shared-in/agent-a",
      "access_mode": "ro",
      "source_status": "running"
    }
  ],
  "count": 1
}

# GET /api/agents/{name}/folders/consumers response
{
  "source_agent": "agent-a",
  "consumers": [
    {
      "agent_name": "agent-b",
      "mount_path": "/home/developer/shared-in/agent-a",
      "access_mode": "ro",
      "status": "running"
    }
  ],
  "count": 1
}
```

### Business Logic

#### Agent Creation Flow (`services/agent_service/crud.py`)

**Bug Fix (2026-01-23)**: Previously, when agents were created from local templates with `shared_folders` config in `template.yaml`, the config was parsed but not persisted to the database before container creation. This meant the volume mounting code at lines 406-450 would find no config and skip mounting. The fix ensures template config is extracted and saved to DB first.

**Phase 1: Template Extraction** (Lines 91-92, 173-179)

During local template processing, `shared_folders` config is extracted from `template.yaml`:

```python
# Line 91-92: Initialize tracking variable
template_shared_folders = None

# Lines 173-179: Extract from template.yaml during local template load
shared_folders_config = template_data.get("shared_folders", {})
if shared_folders_config:
    template_shared_folders = {
        "expose": shared_folders_config.get("expose", False),
        "consume": shared_folders_config.get("consume", False)
    }
```

**Phase 2: DB Upsert Before Container Creation** (Lines 394-404)

The template config is persisted to DB **before** volume mounting, ensuring volumes are correctly attached on first container creation:

```python
# Phase 9.11: Agent Shared Folders - mount shared volumes based on config
# First, write template-defined shared folder config to DB (if defined)
if template_shared_folders:
    try:
        db.upsert_shared_folder_config(
            agent_name=config.name,
            expose_enabled=template_shared_folders.get("expose", False),
            consume_enabled=template_shared_folders.get("consume", False)
        )
        logger.info(f"Applied template shared folder config for {config.name}: ...")
    except Exception as e:
        logger.warning(f"Failed to apply template shared folder config for {config.name}: {e}")
```

**Phase 3: Volume Mounting** (Lines 406-450)

1. Check if agent has shared folder config: `db.get_shared_folder_config(config.name)`
2. If `expose_enabled`:
   - Create Docker volume `agent-{name}-shared` with labels (lines 410-422)
   - **Volume ownership fix**: Run alpine container to chown to UID 1000 (lines 424-434)
   - Mount at `/home/developer/shared-out` (rw) (line 436)
3. If `consume_enabled`:
   - Get the consumed folders with their mode: `helpers.consumed_shared_folders(config.name, owner_username)` — the creator is passed in, because the ownership row is written after the container is built
   - For each, check if source volume exists
   - Mount volume at `/home/developer/shared-in/{agent}` with that mode (`rw` or `ro`)

#### Agent Start Flow - Container Recreation (`services/agent_service/lifecycle.py:176-225`)

1. Check if shared folder mounts match config: `check_shared_folder_mounts_match(container, agent_name)` (line 196)
2. If mounts don't match, recreate container: `recreate_container_with_updated_config()` (line 205)
3. Start the (possibly new) container (line 208)
4. Inject Trinity meta-prompt and credentials

#### Helper: `check_shared_folder_mounts_match()` (`services/agent_service/helpers.py:267-307`)

Compares container's actual mounts to database config:
1. If no config exists, verify no shared mounts present (lines 272-280)
2. If `expose_enabled`, verify `/home/developer/shared-out` is mounted (lines 286-291)
3. If `consume_enabled`, verify every folder `consumed_shared_folders` gives is mounted **with its mode** (the mount's `RW` flag), and that no other `shared-in/` mount is present (ent#739)
4. Returns `True` if mounts match, `False` if recreation needed — so a container built under an older rule, or before the owner's authority changed, is rebuilt at its next start

#### Helper: `recreate_container_with_updated_config()` (`services/agent_service/lifecycle.py:227-370`)

Recreates container with updated volume mounts:
1. Extract config from old container (image, env vars, labels, ports, resources)
2. Stop and remove old container (lines 274-278)
3. Build new volume configuration:
   - Preserve all non-shared-folder mounts (bind and volume types) (lines 287-298)
   - Add shared folder mounts based on current config (lines 300-341)
   - Volume ownership fix for newly created volumes (lines 318-328)
4. Create new container with same settings + updated mounts (lines 348-370)
5. Log recreation message

#### Agent Deletion Flow (`routers/agents.py`)

1. Delete shared folder config from database: `db.delete_shared_folder_config(agent_name)`
2. Delete shared volume if exists:
   ```python
   shared_volume = docker_client.volumes.get(shared_volume_name)
   shared_volume.remove()
   ```

#### Config Update Flow (`services/agent_service/folders.py:98-138`)

1. Validate owner permission: `db.can_user_share_agent()` (line 114)
2. Update database config: `db.upsert_shared_folder_config()` (line 125)
3. Return `restart_required: True` (line 136)
4. User restarts agent to apply mounts (triggers container recreation if needed)

---

## Data Layer

### Database Schema

```sql
CREATE TABLE IF NOT EXISTS agent_shared_folder_config (
    agent_name TEXT PRIMARY KEY,
    expose_enabled INTEGER DEFAULT 0,
    consume_enabled INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
```

### Indexes

```sql
CREATE INDEX IF NOT EXISTS idx_shared_folders_expose ON agent_shared_folder_config(expose_enabled);
CREATE INDEX IF NOT EXISTS idx_shared_folders_consume ON agent_shared_folder_config(consume_enabled);
```

### Pydantic Models (src/backend/db_models.py)

```python
class SharedFolderConfig(BaseModel):
    agent_name: str
    expose_enabled: bool = False
    consume_enabled: bool = False
    created_at: datetime
    updated_at: datetime

class SharedFolderConfigUpdate(BaseModel):
    expose_enabled: Optional[bool] = None
    consume_enabled: Optional[bool] = None

class SharedFolderMount(BaseModel):
    source_agent: str
    mount_path: str
    access_mode: str = "rw"
    currently_mounted: bool = False
    mode_differs: bool = False

class SharedFolderInfo(BaseModel):
    agent_name: str
    expose_enabled: bool
    consume_enabled: bool
    exposed_volume: Optional[str] = None
    exposed_path: str = "/home/developer/shared-out"
    consumed_folders: List[SharedFolderMount] = []
    restart_required: bool = False
```

### Database Operations (src/backend/db/shared_folders.py)

| Method | Line | Description |
|--------|------|-------------|
| `get_shared_folder_config(agent_name)` | 38-54 | Get config or None |
| `upsert_shared_folder_config(agent_name, expose, consume)` | 56-118 | Create/update config |
| `delete_shared_folder_config(agent_name)` | 120-133 | Delete on agent removal |
| `get_agents_exposing_folders()` | 139-152 | List agents with expose=True |
| `get_available_shared_folders(requesting_agent)` | 154-176 | Permission-filtered list |
| `get_consuming_agents(source_agent)` | 178-203 | Agents that will mount source |
| `get_shared_volume_name(agent_name)` | 209-216 | Static: `agent-{name}-shared` |
| `get_shared_mount_path(source_agent)` | 218-225 | Static: `/home/developer/shared-in/{source}` |

### Volume Naming

- Shared volume: `agent-{name}-shared`. A renamed agent keeps the volume it had, so never build this name for an existing agent: use `folder_volumes.folder_volume` (#1669). Files a rename left in another volume are named in `older_volumes` on the folders and file-sharing reads, for whoever manages the agent; the panels show them as a warning
- Mount path (expose): `/home/developer/shared-out`
- Mount path (consume): `/home/developer/shared-in/{source_agent}`

---

## Docker Integration

### Volume Creation (services/agent_service/crud.py:412-422)

```python
docker_client.volumes.create(
    name=f"agent-{name}-shared",
    labels={
        'trinity.platform': 'agent-shared',
        'trinity.agent-name': name
    }
)
```

### Volume Ownership Fix (services/agent_service/crud.py:424-434)

Docker creates volumes as root. Fix by running alpine container:

```python
if volume_created:
    docker_client.containers.run(
        'alpine',
        command='chown 1000:1000 /shared',
        volumes={shared_volume_name: {'bind': '/shared', 'mode': 'rw'}},
        remove=True
    )
```

### Volume Mounting

```python
volumes = {
    # Exposed folder (if expose_enabled)
    f"agent-{name}-shared": {'bind': '/home/developer/shared-out', 'mode': 'rw'},
    # Consumed folders (if consume_enabled, for each permitted source);
    # mode from helpers.consumed_shared_folders: 'rw' or 'ro'
    f"agent-{source}-shared": {'bind': f'/home/developer/shared-in/{source}', 'mode': mode}
}
```

### Container Recreation

Docker cannot add volumes to existing containers. When config changes:
1. User toggles expose/consume in UI
2. Backend updates database, returns `restart_required: true`
3. User clicks Start/Restart
4. Backend checks if mounts match config
5. If mismatch, container is recreated with correct mounts

---

## Permission Integration

Shared folders respect the Agent Permissions system (Req 9.10):

1. Agent B can only mount Agent A's folder if:
   - Agent A has `expose_enabled=True`
   - Agent B has `consume_enabled=True`
   - Agent B has permission to call Agent A (via `agent_permissions` table)
   - Agent B's owner can open Agent A (trinity#4577 — an edge the owner cannot use mounts nothing)

2. Permission check in `get_available_shared_folders()` (src/backend/db/shared_folders.py), a fixed number of queries however many agents expose a folder:
   ```python
   permitted = set(self._permission_ops.get_permitted_agents(requesting_agent))
   candidates = [a for a in exposing_agents if a != requesting_agent and a in permitted]
   usable = self._permission_ops.read_owner_usable_targets(requesting_agent, candidates, owner_username)
   ```
   Every consumer reads eligibility here — container create (which passes the creator as `owner_username`, because the ownership row is written after the container is built), recreate, the drift check (`check_shared_folder_mounts_match`) and the folder listings — so an owner who can no longer open the source makes the live mount drift and the next start recreates the container without it. A share that ends also removes the edge (FR-3, below), and the sweep rebuilds a running consumer without the mount at its first idle moment.

3. Consumer discovery in `get_consuming_agents()` (src/backend/db/shared_folders.py):
   ```python
   if (self._permission_ops.is_permitted(agent, source_agent)
           and self._permission_ops.read_owner_bound(agent, source_agent)):
       available.append(agent)
   ```
   Per agent: each consumer has its own owner, which the batch form does not cover.

   **An owner bound that cannot be read is not a "no" (trinity#5380).** Both accessors raise `OwnerBoundUnreadable` instead of leaving the folder out, and each caller decides. The start-time drift check and the rebuild tail keep the `shared-in` mounts the container had, but only those whose source still exposes and that the agent still holds the permission to (`helpers.shared_folders_kept_on_unknown`; both reads are made apart from the bound). An unknown answer does not take a folder away (as for an unreadable volume, #2196), while a mount whose permission or Expose is gone is still dropped: ending a share removes the permission in the same step (FR-3), so the sweep's rebuild of an ended share never puts the folder back. The rebuild keeps the mode the folder was mounted with and adds nothing the old container did not have; an owner who lost access another way keeps the next-start rule (stated limit 3). If the permission read fails too, the drift check keeps the mounts and the rebuild builds without them, with a warning. The rebuild tail matters on its own: the MCP-key rotation and the repository binding rebuild a running agent with no drift check first, a start rebuilds for other drift (the system agent's key re-bake, a changed key or limit) whatever the folder check said, and the old container is gone by then. The recovery rebuild (`recreate_missing_container`) has no old container and builds without the consumed folders. `strict` (system apply's `restart_required`) raises; the create path builds without the consumed folders, since nothing is mounted yet; the three folder routes answer 503.

4. Status (`GET /api/agents/{name}/folders`): `restart_required` is also true while a `shared-in` mount is on the container but no longer expected (its edge removed or unusable, or consume turned off), so the tab never says "no restart needed" while a revoked mount is live (trinity#4577).

4. **The mode follows authority** (core-agent.md §9.3 FR-1). `helpers.consumed_shared_folders(agent)` is the one rule read by the create path, the rebuild tail (`lifecycle._provision_folders_and_run_agent_container`), the drift check and the three folder routes. For each available source, `helpers.shared_folder_mount_mode(owner, source)` with the consumer's live owner:

   | Consumer's owner on the source | Mount |
   |---|---|
   | owner of the source, or an admin (`can_user_share_agent`) | `rw` |
   | holds a share only (`can_user_access_agent`) | `ro` |
   | cannot open it, or the consumer has no owner | none |

   The edge still decides *whether* (an edge means "may call"); the owner's authority decides *how*. `GET …/folders` reports the rule's `access_mode`, keeps `currently_mounted` meaning "mounted, in any mode", adds `mode_differs`, and counts a missing mount, a mode that differs, or a `shared-in` mount the rule no longer gives, as `restart_required`. A Files-route write, folder creation or delete inside a folder the container mounts read-only (for a delete, also one holding such a folder) answers 409 `read_only_folder` (`files._refuse_read_only_mount`, from the container's `Mounts`, before the agent is asked). Nobody can change a file there, whoever asks, so the answer is the same for every tier and leaves no audit row, like the running check; a refusal the agent server would make inside the folder (a folder the agent runs scripts from) is not reached; `…/folders/available` and `…/folders/consumers` carry `access_mode` and leave out a consumer whose owner the rule gives no mount; `…/folders/consumers` still lists, as before, the agents that would mount the folder while Expose is off (the Folders panel asks for it only while exposing).

5. **Ending a share withdraws the edges that rested on it** (FR-3). `db.unshare_agent_withdrawing_edges` (`db/agent_settings/sharing.py`) deletes the share and, in the same transaction, every edge `X → A` whose source is owned by that account, with its per-skill grants — unless the account still opens A (owner or admin). Both share-ending routes use it — `DELETE /api/agents/{name}/share/{email}` and `POST /api/agents/{name}/clients/revoke` — and their audit rows carry `withdrawn_edges`. Granting access again does not restore the edges.

6. **A running consumer whose share has ended converges at its first idle moment** (FR-4). `services/shared_folder_mount_sweep.py` runs in every worker; only the holder of the `sharedfolders:sweep:leader` lease ticks (every 5 s; the lease fails CLOSED, so with Redis down nothing is rebuilt until it is back). Every 60 s it scans the running agents with consuming turned on, and the running agents whose container still mounts a `shared-in` folder with it turned off (from Docker's list summary; if that list cannot be read, the consume setting alone decides); between scans it re-checks only the agents still pending and those the two share-ending routes name (`note_withdrawn`, a Redis hint that only shortens the wait). For each, `helpers.shared_folder_mounts_beyond_authority(container, agent)` lists the `shared-in` mounts that give more than the owner's authority (authority only, so an owner removing their own edge or turning Expose off keeps the next-start rule). A mount whose source was renamed since it was built is resolved to the renamed agent through its pinned volume base (`db.get_volume_base_holder`, #1664). The sweep rebuilds a consumer only when one of those mounts rests on a share that has ended: the edge is gone and the owner can no longer open the source. That is read from the state, so a permission granted without a share and removed later meets it as well. Every other difference is `next_start`. A pending consumer is rebuilt through `lifecycle.start_agent_internal(..., only_if_running=True)` (the ordinary drift recreate) in this order:
   - the lease is confirmed again (one Lua compare-and-expire); a lost lease ends the pass;
   - an agent being started (`agent_run_state.is_starting`) is left for the next tick;
   - the per-agent claim `sharedfolders:sweep:rebuilding:<agent>` is taken (`SingleFlightLock`, used only when `held`, so it fails closed);
   - an agent a person is acting on (`sharedfolders:sweep:hold:<agent>`, below) is left alone;
   - everything is read again; then, under the per-agent switch lock, `agent_has_running_execution` is checked once more;
   - the start runs, with the claim and the lease kept alive every 30 s (execution admission does not wait for it: an execution admitted in the seconds the rebuild takes ends with the old container, core-agent.md §9.3 stated limit 4); the start refuses (`lifecycle.AgentNotRunning`, before any side effect) an agent with no container or a stopped one;
   - afterwards: if a person's action began during the rebuild, the agent is stopped for them (`left_stopped`). A hold Redis cannot read at that point is read again, once a second for up to 30 s (`HOLD_REREAD_SECONDS`, inside what the claim has left), so a short outage does not stop a healthy agent; if it is still unreadable the agent is left stopped, audited with `hold: unreadable`, and stays stopped until someone starts it; otherwise the container is read again and the outcome is `rebuilt` only if no ended share's mount is left (else `not_applied`);
   - the claim is released.

   At most one agent is started per pass. A `failed` or `not_applied` agent is retried after 10 minutes; after 3 unsuccessful tries it is `gave_up` and left for its next start, until its state changes or the backend restarts. Audited as `shared_folder_mounts_reapplied` (details: `outcome`, `sources`): `rebuilt`, `failed`, `not_applied`, `gave_up`, `left_stopped`. Nothing pending is stored: a busy consumer stays in the worker's in-memory set and is looked at again every tick with no time limit, and after a backend restart the next full scan finds it again from state. Left alone: a stopped consumer (its next start applies the rule), an ephemeral agent (volume-less, ent#69; keeps its mounts until discarded), the system agent (#1816), an agent with no owner row (mid-creation), a mount of a source that no longer exists.

   **A person's stop, delete or rename holds the sweep off while it acts.** `async with hold_for_person_action(agent):` adds one token for this action to the set `sharedfolders:sweep:hold:<agent>` (TTL 300 s) and waits, at most 120 s, while the agent's claim exists; inside the block the action reads the container and stops or removes it, and the token is removed when the block ends, whether it succeeds or raises. The agent is free once the last action's token is gone. The token is left to its TTL only when the wait ran out or Redis could not say whether a rebuild was under way, so that rebuild still sees it; the TTL otherwise only clears the hold of a request that never finished. Callers: `POST /api/agents/{name}/stop`, `DELETE /api/agents/{name}`, `rename.rename_agent_now`, `fleet_ops_service.stop_fleet_impl`, and the deploy's stop of the previous version. The sweep sets its claim before it reads the hold, and the person sets the hold before reading the claim, so one of them always sees the other. With Redis down the action goes ahead without waiting (after the Redis client's connect attempt, at most 1 s), and the sweep rebuilds nothing.

   **When**: an idle consumer the share-ending route names is looked at within about 5 s; the rebuild takes about as long as a stop and a start (about 15–20 s in the real run, 10 s of it the stop timeout). Later: one found only by the 60 s full scan, a busy one (after its execution), one a person is acting on (after that action), one queued behind another rebuild, a failed one (10 minutes), any while Redis is down.

   **What a rebuild costs the consumer's owner**: tens of seconds without an answer; an open terminal freezes without a message and closes when its client's keepalive gives up (about 100 s in the web terminal); any process the agent left running ends; anything outside the agent's volumes is lost (packages installed at run time, `/tmp`); the workspace, credentials and session files are kept. Like any start it applies every pending configuration change, which can move the agent to a newer base image or give it a new MCP key.

7. **Upgrade**: no migration, no new setting. An agent running when the fix is deployed keeps the mode or mount it was built with until its next start (the start path's drift check rebuilds it then). The one exception is a mount whose share has already ended with its edge gone: the sweep rebuilds that agent once it is idle. A Docker daemon or host restart brings the same container back and changes nothing. `GET …/folders` shows `restart_required: true` meanwhile; to close the window at once, an admin restarts the affected agents. A share removed **before** the upgrade withdrew no edge: the edge stays until it is removed, and a running consumer keeps its mount until its next start. Removing that permission (`DELETE /api/agents/{consumer}/permissions/{source}`, an admin or the consumer's owner) turns it into an ended share, and the sweep rebuilds a running consumer without the folder at its first idle moment.

8. **Stated limit**: write access is decided by the consumer's owner. Anyone that owner lets work inside the consumer works with the consumer's mounts as they are.

---

## Side Effects

- **Docker Volumes**: Created/deleted on agent lifecycle
- **Container Recreation**: On start when mounts don't match config
- **No WebSocket**: No real-time updates (config changes require restart)
- **No Audit Log**: Currently not implemented for folder operations

---

## Error Handling

| Error | HTTP Status | Handler Location | Description |
|-------|-------------|------------------|-------------|
| Not owner | 403 | folders.py:115 | Only owner can modify folder sharing |
| Agent not found | 404 | folders.py:119 | Container doesn't exist |
| Volume error | 500 | Container creation | Docker volume operation failed |
| No access | 403 | folders.py:32 | User can't access this agent |

---

## Security Considerations

1. **Permission-Gated**: Only permitted agents can mount folders
2. **Owner-Only Config**: Only agent owner can enable/disable sharing
3. **Access follows authority**: a consume mount is `rw` only when the consumer's owner may manage the source; a share holder's consumer mounts `ro`; ending the share removes the mount (see [Permission Integration](#permission-integration))
4. **Isolation**: Each agent's shared-out is a separate volume
5. **No Direct Access**: Users can't directly access shared volumes

---

## Testing

### Prerequisites
- Trinity platform running (`./scripts/deploy/start.sh`)
- At least two agents created (agent-a, agent-b)
- Same owner for both agents (for permission grant)

### Test Steps

1. **Enable Expose on Agent A**:
   - Open Agent A detail page -> Shared Folders tab
   - Toggle "Expose Shared Folder" ON
   - Verify: Config saved, restart required message shown

2. **Enable Consume on Agent B**:
   - Open Agent B detail page -> Shared Folders tab
   - Toggle "Mount Shared Folders" ON
   - Verify: Config saved, restart required message shown

3. **Grant Permission (if not same owner)**:
   - Open Agent B detail page -> Permissions tab
   - Enable permission to call Agent A
   - Verify: Permission granted

4. **Restart Both Agents**:
   - Stop and start Agent A
   - Stop and start Agent B
   - Verify: No errors in container logs

5. **Verify Mounts**:
   - Agent A: `docker exec agent-agent-a ls -la /home/developer/shared-out`
   - Agent B: `docker exec agent-agent-b ls -la /home/developer/shared-in/agent-a`

6. **Test File Sharing**:
   - Agent A: `docker exec agent-agent-a touch /home/developer/shared-out/test.txt`
   - Agent B: `docker exec agent-agent-b ls /home/developer/shared-in/agent-a/`
   - Verify: `test.txt` visible in Agent B

### Edge Cases

1. **Permission Revoked**: Remove permission -> Restart -> Folder should not be mounted
2. **Source Stopped**: Source agent stopped -> Consumer still sees last files
3. **Config Toggle**: Toggle off expose -> Restart -> Volume still exists but not mounted

### Template-Based Agent Test (2026-01-23 Fix)

1. Create template with `shared_folders` config in `template.yaml`:
   ```yaml
   shared_folders:
     expose: true
     consume: false
   ```

2. Create agent from template: `POST /api/agents` with `template: "local:my-template"`

3. Verify volume is mounted on first creation (no restart needed):
   ```bash
   docker exec agent-{name} ls -la /home/developer/shared-out
   ```

### Cleanup

1. Disable expose/consume toggles
2. Restart agents
3. Optionally: `docker volume rm agent-agent-a-shared`

### Status: Tested 2025-12-13, Updated 2026-01-23

---

## Related Flows

- **Upstream**: [agent-permissions.md](agent-permissions.md) - Permission grants control folder access
- **Related**: [agent-lifecycle.md](agent-lifecycle.md) - Volume mounting during create
- **Related**: [file-browser.md](file-browser.md) - Could extend to browse shared folders

---

## Future Enhancements

1. **Read-only label in the Folders panel**: the mode is on the API; the panel shows no label yet
2. **Selective Folders**: Choose specific agents to mount (not all)
3. **File Browser Integration**: Browse shared-in folders in File Manager (`/files`)
4. **Sync Indicators**: Show when files changed in shared folders
5. **Volume Size Limits**: Prevent runaway disk usage
6. **Audit Logging**: Add audit events for folder config changes
