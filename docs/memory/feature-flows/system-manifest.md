# Feature: System Manifest Deployment

## Overview
Deploy multi-agent systems from YAML manifests via a single API call. This is a "recipe" deployment model where agents are created from a manifest but become independent after creation (not declaratively bound to the manifest). Feature includes agent creation, conflict resolution, permissions, shared folders, schedules, auto-start, MCP tools, backend management endpoints, **automatic tagging** (ORG-001 Phase 4), and **System View auto-creation**.

## User Story
As a platform user, I want to deploy multiple coordinated agents from a YAML configuration so that I can quickly stand up multi-agent systems without manually creating each agent, configuring permissions, setting up shared folders, and creating schedules.

## YAML Manifest Format

### Minimal Example
```yaml
name: my-system
agents:
  worker:
    template: local:default
```

### Complete Example
```yaml
name: content-production
description: Autonomous content pipeline with orchestrator and workers

prompt: |
  System-wide instructions injected into all agents.
  This updates the global trinity_prompt setting (admin callers only, #4025).
  All agents receive this via CLAUDE.md injection.

# ORG-001 Phase 4: Default tags applied to ALL agents in system
default_tags:
  - production
  - content-team

# ORG-001 Phase 4: Auto-create System View on deploy
system_view:
  name: Content Production
  icon: "📝"
  color: "#8B5CF6"
  shared: true  # Visible to all users

agents:
  orchestrator:
    template: github:YourOrg/orchestrator-agent
    kind: agent       # trinity-enterprise#704: agent (default) | deployment — see github-sync.md
    resources:
      cpu: "2"
      memory: "4g"
    folders:
      expose: true    # Share files with other agents
      consume: true   # Mount shared folders from others
    tags:             # ORG-001 Phase 4: Per-agent tags (in addition to default_tags)
      - lead
      - orchestrator
    schedules:
      - name: daily-planning
        cron: "0 9 * * *"
        message: "Create today's content plan"
        timezone: "UTC"
        enabled: true
        model: claude-sonnet-4-5   # optional (#4151); omitted = the agent's default model
      - name: hourly-check
        cron: "0 * * * *"
        message: "Check progress and adjust"

  writer:
    template: local:default
    folders:
      expose: true
      consume: true
    tags:
      - worker

  editor:
    template: local:default
    folders:
      expose: false
      consume: true
    tags:
      - worker
      - review

permissions:
  preset: orchestrator-workers  # Options: full-mesh, orchestrator-workers, none, explicit
```

### Tag Application Order (ORG-001 Phase 4)

When deploying a system, tags are applied to each agent in this order:

1. **System name** (auto-applied): The system name becomes a tag (e.g., `content-production`)
2. **Default tags** (from manifest root): Applied to ALL agents (e.g., `production`, `content-team`)
3. **Per-agent tags** (from agent config): Applied to specific agents (e.g., `lead`, `worker`)

All tags are normalized (lowercase, deduplicated) before being stored.

### System View Auto-Creation (ORG-001 Phase 4)

If `system_view` is specified in the manifest:
- A System View is created with the specified name, icon, and color
- Filter tags include: system name + default_tags
- The view appears in the Dashboard sidebar for quick agent filtering
- If `shared: true`, all users can see the view

### Permission Presets

**full-mesh**: Every agent can communicate with every other agent
```yaml
permissions:
  preset: full-mesh
```

**orchestrator-workers**: Only orchestrator can call workers, workers cannot call anyone
```yaml
permissions:
  preset: orchestrator-workers
  # Requires an agent named "orchestrator" in the agents section
```

**none**: Clear all default permissions (isolated agents)
```yaml
permissions:
  preset: none
```

**explicit**: Custom permission matrix
```yaml
permissions:
  explicit:
    manager:
      - analyst
      - reporter
    analyst:
      - reporter
    reporter: []  # No permissions
```

## Entry Points

### API Endpoints
- **Deployment**: `POST /api/systems/deploy` - Deploy system from YAML. With an agent key and the template-source allowlist set (trinity-enterprise#591), a member outside the list refuses the whole deploy (403 `template_source_not_allowed`, `members[]`) before any create, and the dry run lists the same members in `failed[]` — one validator (`template_source_policy.manifest_refusals`)
- **Apply** (trinity-enterprise#695): `POST /api/systems/apply` - Reconcile a live system to
  its manifest (create the absent, update the declared fields of the present, report the
  undeclared as drift; never suffix, remove or restart). `dry_run` defaults to `true`;
  persons only. See "Phase 4: Apply" below
- **Management**: `GET /api/systems` - List deployed systems by their system tag (#4129): one
  entry per tag on the caller's accessible agents that has evidence of being a system (its
  auto-created system view, a `system_apply` audit row, or a carrier named `<tag>-*`), with
  the roster agents carrying it; names are never split, a plain tag is not listed, and
  unreadable tags are a 503. Known gap: a bare-named system created by `POST /deploy` with
  no `system_view` and never applied leaves no such evidence, so it is not listed until
  deploy records that its tag is a system (follow-up); likewise a bare system whose only
  evidence is a `system_apply` audit row leaves the list once audit retention prunes that row
- **Details**: `GET /api/systems/{name}` - Get system details
- **Restart**: `POST /api/systems/{name}/restart` - Restart all system agents
- **Export**: `GET /api/systems/{name}/manifest` - Export system as YAML
- **Bundled catalog** (ent#126): `GET /api/systems/manifests` - List the manifests
  shipped in `config/manifests/`
- **Bundled manifest** (ent#126): `GET /api/systems/manifests/{manifest_id}` - The same
  summary plus the raw YAML, for loading into the install editor
- **Teardown** (ent#454, **entitlement-gated — not in this repo**):
  `DELETE /api/enterprise/system-teardown/{name}?dry_run=<bool>` - preview or perform the
  inverse of deploy. Absent (404) on an OSS build; 403 when unentitled. It mounts under
  `/api/enterprise/*` like every other gated module, *not* under `/api/systems`, so the
  OSS prefix stays entirely OSS and Invariant #4's route-order trap does not apply to it

> **Naming adjacency**: `/api/systems/manifests` (the bundled *catalog*) and
> `/api/systems/{name}/manifest` (export an *already-deployed* system) read alike and are
> unrelated. Both catalog routes must stay declared **above** the parameterized routes —
> Invariant #4 applies **twice** here: `/manifests` collides with `GET /{system_name}`, and
> `/manifests/manifest` collides with `GET /{system_name}/manifest`.

### MCP Tools
- `deploy_system` - Deploy from YAML manifest
- `apply_system` (ent#695) - Reconcile a live instance to a manifest: absent members created,
  existing ones updated in place, undeclared tagged agents reported as drift; never suffixes.
  A new tool, not a `mode` on `deploy_system`, so an older build fails closed. `dry_run`
  defaults to **`true`**; 404/405 (no apply route on this build) come back as `not_available`
  with a warning not to fall back to `deploy_system`
- `list_systems` - List deployed systems
- `restart_system` - Restart all system agents
- `get_system_manifest` - Export system configuration as YAML
- `teardown_system` (ent#454) - Remove a deployed system. Ships in the OSS bundle and is
  **license-blind**: it proxies the gated route and degrades honestly rather than throwing
  — 404 (no such build), 403 (not licensed, or an agent key on a human-only verb) and 503
  (membership unverified, retryable) stay three distinct messages. `dry_run` defaults to
  **`true`**, the opposite of `deploy_system`, because an unwanted preview costs a round
  trip and an unwanted execute costs a fleet

### UI
- **Status**: ✅ Install implemented (trinity-enterprise#126, 2026-07-30); **remove**
  implemented behind the entitlement (ent#454, 2026-09-13)
- **Where**: the `#systems` section of the Library page (`/library#systems`). `/templates` redirects, hash preserved.
- **Not built**: a browser for *already-deployed* systems (see Frontend Layer below) —
  which is also why the teardown panel takes a **typed** system name or one handed over
  from a deploy result, never a name read off `GET /api/systems` without confirming it (that
  list names systems by their tag since #4129, but not one deployed bare with no view and
  never applied)

## Frontend Layer

**Status**: ✅ Install surface implemented (trinity-enterprise#126, 2026-07-30).

Pick a bundled manifest / upload a file / paste YAML → preview → deploy. Home is a
stacked `#systems` section on the **Library** page rather than a new NavBar entry (the bar
already has six). It first shipped as a `?tab=` strip on `Templates.vue`; ent#263 then
renamed that page to Library and deliberately chose stacked sections + jump anchors over
tabs, so this conforms to the page's model instead of reintroducing a competing one.
Systems sits directly after Agent Templates because both **install agents** — one template
makes one agent, one manifest makes a whole wired fleet — leaving Skills last as the kind
that configures agents that already exist.

**Components** (`src/frontend/src/components/systems/`):

| Component | Responsibility |
|---|---|
| `SystemInstallPanel.vue` | Source picker (bundled cards / upload / paste), the manifest textarea, Preview + Deploy actions, and the outcome-unknown state |
| `ManifestPreview.vue` | Dry-run render: agents table, permission topology grouped by source, schedules table, blockers, warnings, and the acknowledgement gate |
| `DeployResult.vue` | Post-deploy render: switches on all five `status` values, created/failed lists, prominent warnings, next-action navigation |

**Store**: `src/frontend/src/stores/systems.js` — a new domain-scoped store (Invariant
#6), deliberately **not** added to `systemViews.js`: a *System* is a manifest-deployed
set of agents sharing a name prefix; a *System View* is a saved tag filter over agents.
Different domains that share a word. All calls go through the single `api` axios
instance (Invariant #7).

**Host**: `views/Library.vue` gained a third `<section id="systems">`, plus a "Systems"
jump anchor in the header nav. It is gated on `hasMinRole('creator')`, mirroring
`POST /api/systems/deploy`, and is **hidden outright** below that role rather than
shown-and-disabled — a browse surface gains nothing from a dead panel, and the anchor is
gated with it so the nav never points at a section that is not rendered. `/templates`
still redirects to `/library` with query **and** hash preserved, so older links survive. Note `hasMinRole` is a plain **function** — `composables/useRole.js`'s
own usage docstring says `hasMinRole.value(...)` and is stale.

**Editor**: a plain `<textarea>`. The repo's orphaned monaco-based `components/YamlEditor.vue` (deleted in #2492)
(zero consumers since the Process Engine was decommissioned) was **not** revived: the
production CSP is `script-src 'self'` with no `unsafe-eval` and no `worker-src`, and the
dev server sends the same script policy. Every
acceptance criterion is satisfiable without it. Reviving it (or deleting the unreachable
`monaco-editor` dependency) is a scoped follow-up gated on proving it against the real
nginx CSP.

### Error contract the store must honour

The store never switches on the HTTP status code, because the code alone identifies
none of the six outcomes:

| Outcome | HTTP | Body |
|---|---|---|
| `deployed` / `partial` / `valid` / `invalid` | **200** | full report |
| `failed` (0 agents created) | **500** | **full report AS THE BODY** |
| parse / validation error | 400 | `{detail: "<string>"}` |
| request-model violation (e.g. over the size cap) | 422 | `{detail: [ … ]}` — a **list** |
| unexpected error, possibly after agents exist | 500 | `{detail: "<string>"}` |
| client timeout — **the server keeps deploying** | — | none |

Two are traps. `partial` is a 200, so a naive `.then()` renders a degraded outcome as
clean success. `failed` is a 500 whose body *is* the report, so a naive `catch` discards
exactly the `failed[]` list the "show created + failed" requirement needs. `normalizeError`
in the store collapses all six into one renderable shape and returns the 500-with-a-report
as a **result**, not an error.

### Honesty constraints in the UI

Each corresponds to a real way the backend can mislead a reader:

- **"agents created", never "success"** — `status` describes agent creation only.
  Folder/permission/schedule/tag/start failures land in `warnings[]` with `status` still
  `deployed`, so warnings render as their own prominent panel rather than a footnote.
- **Never "this will deploy"** — `github:` templates are not probed by the preview, and the
  permission topology is resolved against *all* agents while a partial deploy wires up only
  those created. Both limits are stated in the UI.
- **Acknowledgement, not a banner** — a manifest setting `prompt:` replaces the
  platform-wide `trinity_prompt` for **every agent on the instance**, and enabled schedules
  start recurring autonomous executions that spend API budget. Deploy is gated on an
  explicit checkbox. For a non-admin the preview returns `prompt_updated: false` and a
  `prompt_requires_admin:` note (#4025), so only the schedule clause can raise the gate.
- **Duplicate names are confirm-grade** — on a fresh install, re-installing a bundled
  manifest resolves to `_N` suffixes by default and recovery is manual, per agent.
- **No blind retry** — a timeout or bare 5xx renders "outcome unknown — may still be
  running" and offers the agent list instead of a retry, because cancelling the request does
  not cancel the (synchronous, serial) server-side deploy.
- **Preview is bound to its text** — `previewedText` is compared against the textarea, so
  editing after a preview disables Deploy until re-previewed.
- **Plain text only** — manifest descriptions, failure `reason`s and warnings never render
  via `v-html` (H-005). `reason` is credential-sanitized server-side but **not**
  HTML-sanitized.

### Still not built (deliberately out of scope)

- **`SystemDetail.vue` / a deployed-systems browser.** `GET /api/systems` and
  `GET /api/systems/{name}` exist and have no frontend consumer. Unowned; ent#126 scoped
  itself to *installing*, not browsing. This doc previously listed `SystemManifestEditor.vue`,
  `SystemsList.vue` and `SystemDetail.vue` as "planned"; only the install surface shipped, so
  the other two names are retired rather than left as a standing promise.
- **Async deploy with a job id + reconciliation** — the real fix for the timeout window.
- **Remote / registry manifest sources** — ent#14 and ent#108 own those; this ships the tab
  they slot into.
- **Per-agent credential setup after deploy** — ent#127.

## Backend Layer

### Models (`src/backend/models.py`)

**SystemAgentConfig** (Lines 221-227)
```python
class SystemAgentConfig(BaseModel):
    """Configuration for a single agent in a system manifest."""
    template: str  # e.g., "github:Org/repo" or "local:default"
    resources: Optional[dict] = None  # {"cpu": "2", "memory": "4g"}
    folders: Optional[dict] = None  # {"expose": bool, "consume": bool}
    schedules: Optional[List[dict]] = None  # [{name, cron, message, ...}]
    tags: Optional[List[str]] = None  # ORG-001 Phase 4: Per-agent tags
```

**SystemPermissions** (Lines 230-233)
```python
class SystemPermissions(BaseModel):
    """Permission configuration for system agents."""
    preset: Optional[str] = None  # "full-mesh", "orchestrator-workers", "none"
    explicit: Optional[Dict[str, List[str]]] = None  # {"orchestrator": ["worker1", "worker2"]}
```

**SystemViewConfig** (Lines 236-241) - ORG-001 Phase 4
```python
class SystemViewConfig(BaseModel):
    """Configuration for auto-creating a System View on deploy."""
    name: str
    icon: Optional[str] = None  # Emoji (e.g., "📝")
    color: Optional[str] = None  # Hex color (e.g., "#8B5CF6")
    shared: bool = True  # Visible to all users?
```

**SystemManifest** (Lines 244-253)
```python
class SystemManifest(BaseModel):
    """Parsed system manifest from YAML."""
    name: str
    description: Optional[str] = None
    prompt: Optional[str] = None
    agents: Dict[str, SystemAgentConfig]
    permissions: Optional[SystemPermissions] = None
    # ORG-001 Phase 4: Tags and System View support
    default_tags: Optional[List[str]] = None  # Applied to all agents in manifest
    system_view: Optional[SystemViewConfig] = None  # Auto-create System View on deploy
```

**SystemDeployRequest**
```python
class SystemDeployRequest(BaseModel):
    """Request to deploy a system from YAML manifest."""
    manifest: str  # Raw YAML string
    dry_run: bool = False
    # trinity-enterprise#125: abort on first agent-create failure (legacy behavior)
    strict: bool = False
```

**SystemDeployFailure** (trinity-enterprise#125)
```python
class SystemDeployFailure(BaseModel):
    """One agent that failed to create during a system deploy."""
    name: str  # Final (resolved) agent name
    short_name: str  # Short name from the manifest
    template: str
    reason: str  # Sanitized, truncated failure reason
    status_code: Optional[int] = None  # Original HTTP status when HTTPException
```

**SystemDeployResponse**
```python
class SystemDeployResponse(BaseModel):
    """Response from system deployment."""
    # "deployed" (all created) | "partial" (some failed) | "failed" (none created)
    # | "valid" (dry_run) — trinity-enterprise#125
    status: str
    system_name: str
    agents_created: List[str]  # Final agent names created
    agents_to_create: Optional[List[dict]] = None  # For dry_run preview
    prompt_updated: bool
    permissions_configured: int = 0
    schedules_created: int = 0
    tags_configured: int = 0  # ORG-001 Phase 4: Total tags applied
    system_view_created: Optional[str] = None  # ORG-001 Phase 4: View ID if created
    warnings: List[str] = []
    failed: List[SystemDeployFailure] = []  # trinity-enterprise#125
```

### Service Layer (`src/backend/services/system_service.py`)

#### parse_manifest() (Lines 18-90)
```python
def parse_manifest(yaml_str: str) -> SystemManifest:
    """
    Parse YAML string into SystemManifest.

    Validates:
    - YAML syntax (using yaml.safe_load)
    - Required fields: name, agents (at least 1)
    - Section types (#4895): top-level fields (`name`, `description`, `prompt`, `agents`, `permissions`, `permissions.preset`, `permissions.explicit`, `default_tags`, `system_view`, `system_view.*`) and per-agent fields (`template`, `resources`, `folders`, `schedules`, `tags`) must have their expected YAML types; wrong types raise `ValueError` (HTTP 400) naming the field and expected shape
    - Each agent has required field: template
    - ORG-001 Phase 4: Parses default_tags, system_view, per-agent tags

    Raises:
        ValueError: If YAML is invalid, missing required fields, or has wrong section types
    """
```

**Example Error**:
```
ValueError: "YAML parse error: mapping values are not allowed here..."
ValueError: "Missing required field: name"
ValueError: "Missing required field: agents (must have at least 1)"
ValueError: "Field 'agents' must be a YAML object mapping agent names to configs"
ValueError: "Agent 'worker' missing required field: template"
```

#### validate_manifest() (Lines 93-194)
```python
def validate_manifest(manifest: SystemManifest) -> List[str]:
    """
    Validate manifest and return warnings.

    Validates:
    - System name: 1-50 chars, lowercase alphanumeric + hyphens, start/end with alphanumeric
    - Agent names: lowercase alphanumeric + hyphens
    - Template format: must start with "github:" or "local:"
    - Permissions: can't have both preset and explicit
    - Permission preset values: full-mesh, orchestrator-workers, none
    - `orchestrator-workers` preset requires an agent keyed `orchestrator` (#4895; raises `ValueError` -> HTTP 400)
    - Permission references: all agents must exist
    - Schedules: name, cron, message required (cron syntax and timezone are validated in dry run by `resolve_schedule_previews` via `validate_cron_expression`, #4895)
    - ORG-001 Phase 4: Tag format validation (lowercase alphanumeric + hyphens)
    - ORG-001 Phase 4: System view name required if system_view specified

    Returns:
        List of warning messages (empty if all valid)

    Raises:
        ValueError: If validation fails
    """
```

**Validation Rules**:
- System name regex: `^[a-z0-9][a-z0-9-]{0,48}[a-z0-9]$|^[a-z0-9]{1,2}$`
- Agent name regex: `^[a-z0-9][a-z0-9-]*[a-z0-9]$|^[a-z0-9]$`
- Template prefix: `github:` or `local:`
- Permission presets: `full-mesh`, `orchestrator-workers` (requires an `orchestrator` agent), `none`

**Example Refusal (`orchestrator-workers` without `orchestrator`, #4895)**:
```
ValueError: "Permission preset 'orchestrator-workers' requires an agent keyed 'orchestrator' in 'agents'"
```

#### resolve_agent_names() (Lines 179-208)
```python
def resolve_agent_names(
    system_name: str,
    agents: Dict[str, SystemAgentConfig]
) -> Tuple[Dict[str, str], List[str]]:
    """
    Resolve short agent names to final names, handling conflicts.

    Naming convention: {system}-{agent}
    Example: "content-production-orchestrator"

    Conflict resolution: Add _N suffix
    Example: my-agent → my-agent_2 → my-agent_3

    Args:
        system_name: The system name prefix
        agents: Dict of short_name -> agent config

    Returns:
        Tuple of (name_mapping, warnings)
        - name_mapping: {short_name: final_name}
        - warnings: List of conflict warnings
    """
```

**Helper Functions**:
- `agent_exists(name)` (Lines 154-158): Check database for agent ownership record
- `get_next_agent_name(base_name)` (Lines 161-176): Find next available name with _N suffix

**Example Flow**:
```python
# First deployment
resolve_agent_names("my-system", {"worker": ...})
# Returns: ({"worker": "my-system-worker"}, [])

# Second deployment (conflict)
resolve_agent_names("my-system", {"worker": ...})
# Returns: ({"worker": "my-system-worker_2"},
#          ["Agent 'my-system-worker' already exists, will create 'my-system-worker_2'"])
```

**Naming (trinity-enterprise#1030)**: `resolve_agent_names(system_name, agents, naming=)` names each member through `_member_name` — the one rule (`member_name(manifest, short)` / `declared_names(manifest)` are the manifest-level entry points that apply's snapshot and plan and the bundled catalog call). `naming: bare` makes the key the full name (`scout-lead`, not `my-system-scout-lead`); the `_N` suffix on a taken name is unchanged in both modes.

#### configure_permissions() (Lines 215-293)
```python
async def configure_permissions(
    agent_names: Dict[str, str],  # {short_name: final_name}
    permissions: Optional[SystemPermissions],
    created_by: str
) -> int:
    """
    Apply permission configuration based on preset or explicit rules.

    Presets:
    - full-mesh: Every agent can call every other agent
    - orchestrator-workers: Only orchestrator can call workers
    - none: Clear all default permissions
    - explicit: Apply custom permission matrix

    Returns:
        Number of permissions configured
    """
```

**Permission Logic**:
- **full-mesh**: For each agent, grant permission to call all other agents
- **orchestrator-workers**: Grant orchestrator → all workers, clear worker permissions
- **none**: Clear all agent permissions (set to empty list)
- **explicit**: First clear unlisted agents, then apply explicit rules

#### configure_folders() (Lines 296-329)
```python
def configure_folders(
    agent_names: Dict[str, str],
    agents_config: Dict[str, SystemAgentConfig]
) -> int:
    """
    Configure shared folder settings for all agents.

    Calls: db.upsert_shared_folder_config(agent_name, expose_enabled, consume_enabled)

    Returns:
        Number of folder configs created
    """
```

#### create_schedules() (Lines 332-383)
```python
def create_schedules(
    agent_names: Dict[str, str],
    agents_config: Dict[str, SystemAgentConfig],
    owner_username: str
) -> int:
    """
    Create schedules for all agents.

    For each agent with schedules:
    - Create ScheduleCreate object from manifest data
    - Call db.create_schedule()
    - If enabled, add to scheduler_service

    Returns:
        Number of schedules created
    """
```

**Dry-run cron & timezone validation (#4895).** `resolve_schedule_previews` runs
`services.schedule_validation.validate_cron_expression(cron, timezone or "UTC")`
on every schedule in the preview (and `_assess_manifest` runs it for the bundled
catalog). Any cron expression or timezone `create_agent_schedule` would refuse
becomes a preview blocker (`status: "invalid"`, `schedules_preview: []`,
`failed[]` entry naming the agent and schedule).

**Name-match skip (trinity-enterprise#89).** `deploy_manifest` creates each agent
(`create_agent_internal`) and calls `create_schedules` **afterwards**. Since ent#89,
creation itself materializes the *template's* declared `schedules:` block — so this
function is now the **second** schedule producer for the same agent, and a manifest
declaring a name the template also declares would insert a duplicate row (there is no
`UNIQUE(agent_name, name)` index on `agent_schedules`, and adding one is a dual-track
schema change that would fail on installs already holding duplicates).

It therefore reads the agent's existing schedule names once per agent and skips any
manifest entry whose `name` already exists — the same read-then-skip the creation-time
materializer uses — adding each created name to the set so a manifest that repeats a
name within its own block also yields one row. The skip **does not overwrite**: the
template's row survives, including its `enabled` value (manifest entries default
`enabled=True`, template entries default `False`). An unreadable existing set **fails
open** and creates unfiltered — dropping a manifest's schedules would be worse than the
duplicate the guard prevents.

Full flow: [scheduling.md](scheduling.md#1c-template-declared-schedules-at-creation-trinity-enterprise89).
Coverage: `tests/unit/test_ent89_manifest_no_duplicate.py`.

#### configure_tags() (Lines 429-480) - ORG-001 Phase 4
```python
def configure_tags(
    system_name: str,
    agent_names: Dict[str, str],  # {short_name: final_name}
    agents_config: Dict[str, SystemAgentConfig],
    default_tags: Optional[List[str]] = None
) -> int:
    """
    Configure tags for all agents.

    Tag sources (applied in order):
    1. system_name (auto-applied as tag to all agents)
    2. default_tags (from manifest root, applied to all agents)
    3. per-agent tags (from agent config, applied to specific agents)

    All tags are normalized (lowercase, deduplicated).

    Returns:
        Total number of tags configured
    """
```

#### create_system_view() (Lines 483-534) - ORG-001 Phase 4
```python
def create_system_view(
    system_name: str,
    system_view: SystemViewConfig,
    default_tags: Optional[List[str]],
    owner_id: str
) -> Optional[str]:
    """
    Create a System View for the deployed system.

    The view filters by:
    - system_name tag (always included)
    - default_tags (if specified)

    Creates a SystemView in the database with the specified
    name, icon, color, and filter tags.

    Returns:
        View ID if created, None if failed
    """
```

#### start_all_agents() (Lines 537-562)
```python
async def start_all_agents(agent_names: List[str]) -> Dict[str, str]:
    """
    Start all created agents.

    This triggers Trinity meta-prompt injection with the updated trinity_prompt.

    Calls: start_agent_internal(agent_name) for each agent

    Returns:
        Dict of {agent_name: status} where status is 'started' or error message
    """
```

#### Apply mode (trinity-enterprise#695): `apply_manifest()` and its four parts

`deploy_manifest` is CREATE mode and is untouched. Apply is the sibling verb, built from four
functions in this file, so the dry run and the real run share one plan (P-D):

| Function | Kind | What it does |
|---|---|---|
| `read_apply_snapshot(manifest, user)` | reads only | Roster = the live ownership rows the caller may manage (a live owner + `db.can_user_share_agent` + `agent_may_reach(manage=True)`: an agent merely shared with the caller, or a container nobody owns, is outside it), with `docker_service.agent_container_states()` still read (tri-state; `None` → `roster_unreadable`); `system_membership` over it (`tags_readable == False` → `membership_tags_unreadable`; any `prefix`-evidence member → `membership_evidence_prefix_only`). Each declared name: taken (`name in states` / `crud.agent_name_is_taken` / `db.is_volume_base_reserved`) and manageable (`can_user_share_agent` + `agent_may_reach(manage=True)`) → system / ephemeral / no-container / claimed gates, then the member's tags, edges, schedules, folder config, resource override and one container label read (`_member_container`; `None` → `member_reads_unavailable`), and `restart_pending` from `check_resource_limits_match` + `check_shared_folder_mounts_match`; taken but not manageable → `member_name_unavailable` (one text for every case); free → the leftover-volume probe (`crud.create_volume_refusal`) and one template read (`_preflight_template` → `ApplyMemberState.template_failure` + `template_schedules`), then create |
| `resolve_apply_plan(manifest, snapshot)` | pure | Per-member `verdict` + `changes[]` + the ordered write-set (`ApplyOp`s); drift (tagged, undeclared; a `<declared>_<N>` is noted as a suffixed copy); every blocker; prompt and view verdicts. Field rules below |
| `resolve_declared_schedule_actions(declared, live, *, match=schedule_match_policy)` | pure | `create` / `update` (declared fields only) / `in_sync` / `enabled_differs` (report) / `undeclared` (report) / `unlinked` (report) / `ambiguous` + `declared_twice` (blockers). `schedule_match_policy` is the ent#694 / #1198 seam: exact name, unique on both sides, by default |
| `execute_apply_plan(plan, …, lease)` | writes only | Creates absent members (the `AgentConfig` create builds) and tags each with the system tag at once; filters every other write to members that exist; then tags, edges, folders, resource overrides, schedules, prompt, view, phase by phase; then starts the created members one at a time. Every write's outcome comes from the writer's return value; nothing raises after the first write |

Field rules (existing members): tags `add_agent_tag` (never `set_agent_tags`); edges from
`resolve_permission_edges` over the full map, self-edges dropped, missing ones `add_agent_permission`
(never `set_agent_permissions`), extras between declared members reported `permission_extra`;
the owner bound (trinity#4985, the Permissions tab's rule): a missing edge whose source's owner
cannot open its target is the blocker `permission_owner_cannot_use` (names both agents; the whole
run is refused before any write, dry run alike), a stored declared one is reported
`permission_no_effect` with a warning and kept (both add that a shared folder already mounted from the target stays until the member restarts, since the mount goes only at its next start). `read_apply_snapshot` reads it into
`ApplyMemberState.owner_usable` (`_read_owner_bound`, `db.owner_usable_targets` with the recorded
owner, fails closed), judging only targets the caller manages or will create (any other target
already refuses the run as `member_name_unavailable`, and no claim is made about it); a target the run will create is predicted usable only when the member's
owner is the caller or an admin (create makes the caller its owner); edges from a member to create
always pass;
folders only the declared keys; resources a declared key that differs from the effective value
(override → label → default) written with `set_resource_limits`, the omitted key's stored value
kept; template reported `template_differs`; schedules updated in place through `update_schedule`,
never `enabled`, created as the agent owner, an update the caller cannot make refused up front
(`schedule_not_updatable_by_caller`); a schedule's `model` (MODEL-001) is written on create and
compared on update only when the entry declares it, named in the dry run and the result like any
other schedule field, and exported only when set (#4151 — it was silently dropped before); prompt written only by an admin; view found among the
caller's own or shared views by `SYSTEM_VIEW_AUTO_DESCRIPTION` + the system tag. Members apply
creates get create's semantics; their template-dependent fields (a same-named template schedule,
a template resource that overrides a declared one) are resolved after the create, against a fresh
read. For a `local:` template the dry run predicts the schedule half of that read (below). `APPLY_FIELD_CLASSIFICATION` classifies every `SystemManifest` / `SystemAgentConfig` field
and schedule key (reconciled / report-only / create-only / inert), pinned by a census test.

**Dry-run fidelity (trinity-enterprise#984)**: two places where the preview and the run disagreed.
- *A leftover workspace volume.* For a free, deployable name (Docker readable), the snapshot asks
  `crud.create_volume_refusal(name)`, the one function create's `_guard_leftover_workspace_volume`
  (#1667) raises its 409 from, so a volume refusal added there reaches both. A refusal → the
  non-retryable blocker `member_<kind>` (today `member_workspace_volume_leftover`, and since #4889
  `member_data_volume_leftover` for a leftover `agent-<name>-public`/`-shared`, which create refuses
  whatever the adopt flag and fails closed on), whose detail is
  create's 409 text (`crud.leftover_workspace_volume_detail`), so the dry run is `invalid` and the
  real run is `refused` (409) before any write or lock key. A probe error →
  `member_reads_unavailable` (503); create itself still proceeds on a probe error. A taken name, a
  `deploy: false` member and an unreadable Docker are never probed. The deploy preview
  (`deploy_manifest(..., dry_run=True)`, `_preview_member_names`) asks the same function for a
  free member name (#4918): a refusal fails the member with create's 409 text, a probe error with a
  retryable 503; a reused deleted name is not probed (its volumes move to the archive name first).
- *A `local:` template's schedules.* `_preflight_template` returns them with its verdict, read as
  create does (`crud._resolve_local_template` on a throwaway config + `normalize_declared_schedules`;
  no template → `[]`, `github:` → `None`, not probed), so `template.yaml` is read once per member
  per preview. `_plan_created_member` builds stand-in rows
  (`_template_schedule_rows`, the fields `reconcile_declared_schedules` stores) and maps the actions
  through `_created_schedule_changes`, the function `_apply_created_schedules` runs over its
  post-create read: `schedule_create`, `schedule_update` (validated over the merged cron/timezone;
  an error is a blocker in the dry run), `enabled_differs` (the template row keeps its state) and
  `schedule_undeclared`, over the rows sorted by name so both runs list them in one order.
  `github:` keeps `pending_template_resolution`, plus one `schedules` line (the template's own rows
  are known only after create). The `created_schedules` op
  is emitted, with `entries: []`, whenever the template's rows are non-empty or unknown, so the
  real run re-reads and reports template-only rows too. With no manifest entry nothing is written,
  so a failed re-read is a `warnings[]` line (the member stays applied) and a failed create skips
  it silently; with entries, a failed re-read is a `failed[]` line per entry. `_apply_report` drops
  every plan-side schedule change of a created member: the executor's own lines replace them when
  it read the schedules back (`ApplyOutcome.schedules_reported`); otherwise the pending form
  (`_pending_schedule_changes`, from the op's `entries`) is shown, never the prediction, and the
  `schedules` line only when the member exists.
  Residual: materialization is non-fatal, so an expected template row can be missing and the run
  then reports `schedule_create` where the preview said `schedule_update`.
- *Create mode.* `deploy_manifest`'s dry run adds one `warnings[]` line per `local:` member whose
  manifest schedule shares a name with a template schedule and differs from it in a field deploy
  would have written (`_template_schedule_collision_warnings`, over the preflight's read): deploy
  keeps the template's row and its `enabled`. `schedules_preview` is unchanged.

**Bare adoption (trinity-enterprise#1030)**: `read_apply_snapshot` marks a bare, managed, tag-less member `ApplyMemberState.untagged` instead of gating it `member_claimed_by_another_system`; `_plan_existing_member` turns that into a `member_adopted` change plus a `tag` op for the system tag; `resolve_apply_plan` collects `ApplyPlan.adopted` and the restart/teardown warning (`ApplyPlan.adoption_warning`, built by `_adoption_line`); `_apply_report` copies it to `SystemApplyResponse.adopted` on a dry run (valid or invalid), empties it and drops the line on a refused run, and on a real run keeps only members whose system tag landed (`ApplyOutcome.tags_landed`, per (name, tag)) with the line in the past tense (#4130).

#### export_manifest() (Lines 414-551)
```python
def export_manifest(system_name: str, agents: List[Dict]) -> str:
    """
    Export a system as a YAML manifest.

    Process:
    1. Extract short names (remove system prefix)
    2. Retrieve template, resources from Docker labels
    3. Fetch folders config from database
    4. Fetch schedules from database
    5. Detect permission pattern (full-mesh, explicit, or none)
    6. Include global trinity_prompt if set
    7. Convert to YAML

    Returns:
        YAML string representing the system configuration
    """
```

**`kind` round-trip (trinity-enterprise#704, PR #3022 review)**: `kind` is not
persisted, so export reads it back from the git binding. A pull-only git member
(`source_mode` on, auto-sync off) exports `kind: deployment`, so a redeploy never
hands it the agent default's working branch and auto-push. A member that pushes
(a working branch, or fork-to-own: source mode on its own fork with auto-sync on)
or has no git binding exports no `kind`. An agent that asked for `agent` but fell
back to pull-only exports as a deployment too — the conservative direction.
**Known limit:** export infers fork-to-own from "source mode + auto-sync on". An
owner who turns auto-sync on for a deployment in Settings → Git sync makes it
read as a pushing agent, so it exports with no `kind` (and its badge says it
saves to its default branch, while the heartbeat refuses to push there).
Rejecting that toggle for non-fork source-mode agents needs a persisted fork
marker, which `agent_git_config` does not have yet.

**Permission Detection Logic** (#4128): one pass over every member, through
`db.get_permitted_agents` (the read apply's snapshot makes). Each member with a
manifest key gets its edge targets filtered to members first — an edge leaving
the system cannot be represented — and mapped to short names. Then:
- `preset: full-mesh` when at least two keyed members exist and every keyed
  member reaches every other keyed member. Tag-only members (no manifest key,
  named in the `# unobserved: members omitted` header) are outside that universe.
- Otherwise `explicit`, listing only members with at least one in-system edge.
- No in-system edge at all: no `permissions` block (apply reads an absent block
  as "no desired edges").
The block no longer depends on roster order: it used to probe `agents[0]` only,
so a system whose first member had no outgoing edge exported none. Any failed
edge read drops the whole block and names `permissions` in the
`# unobserved: could not be read` header.

**Folders on export** (#4128): `db.get_shared_folder_config(member)`, a pydantic
row read by attribute; `folders:` is emitted only when `expose` or `consume` is
on. A failed read names `folders of <member>` in the `# unobserved:` header, so an
absent key never reads as "both off". (Until #4128 the read called a facade
method that does not exist, so no export carried `folders`.)

**Bug Fix (2025-12-18)**:
- Line 542: Changed `db.get_setting()` → `db.get_setting_value()` to avoid Python object serialization in YAML

**Runtime on export (trinity-enterprise#1383)**: `_export_runtime` writes `runtime` / `runtime_model` when a redeploy without them would not get the same agent: on any runtime but Claude Code, and on every member when the instance default is not Claude Code. Both are create-only on apply. No `runtime:` means "this instance's default". A member with no container (`needs_start`), an unknown runtime and a model that could not be read (`read_runtime_model(strict=True)`) are named in `# unobserved:`.

**Naming on export (trinity-enterprise#1030)**: `export_manifest(system_name, agents, *, naming=None)` — `naming` overrides (the route's `?naming=`); None infers `bare` when `_member_short_name` finds no prefixed member, else `prefixed`. `_member_short_name(full, system, naming)` returns the full name under `bare`, so the agents loop and both permission loops key members through the one helper. Omitted members put a leading `# unobserved:` comment line on the YAML.

**Round trip (#4132)**: export → `POST /api/systems/apply` with `dry_run: true` on the same system is `valid`, every member `unchanged`, no write and no drift (`tests/unit/test_4132_export_round_trip.py`, the real exporter and the real route function). Three rules hold it. (1) Order: `export_manifest` sorts the members by name at entry, each member's tags, its schedules by name and its resource keys, so two exports are byte-identical; `sort_keys=False` stays, because key order inside a block is fixed by construction. (2) Held values: `skills.plan`, `grants.plan` and `gates.plan` run the library, catalog or `validate_gate_changes` verdict only on a value apply would write; a declared gate is in sync against a stored `set` row with an equal approver and an omitted or equal deadline (a `library_default` row is still a write). (3) Unobserved: `seats.export_member` raises `SeatUnobserved` when `resolve_seat` answers `no_answer` (named `seat of <member>`), `seats.read_member` turns it into case `unobserved` and `plan` reports `seat_unobserved` with the no-answer note; every exported member, whatever the caller can read, is listed in the `# unobserved: person seats are not exported …` line (the seam answers per seat, no listing hook), so declared `person_seats:` dry-run as `seat_unobserved` reports. The template is the `trinity.template` label verbatim, the same label apply compares, so it round-trips with no `template_differs`.

**Skills (trinity-enterprise#1030)**: `services/system_apply/skills.py` owns `skills:` / `skill_sets:` — `read_library` (one verdict per declared name, into `ApplySnapshot.skill_verdicts` / `skill_set_verdicts`), `read_member` (individual rows + `skill_set_service.held_sets`, into `ApplyMemberState.skills` / `skill_sets`), `plan` (called from `resolve_apply_plan` via `_plan_skills` for created and managed members), `run` (`_run_op` kinds `skill_assign` / `skill_set_assign`, last in `_APPLY_OP_PHASES`). Writes call `skill_assignment_service.assign_and_deliver` / `assign_set_and_deliver`, the sequence the skills router's assign route now also calls. Deploy: `assign_manifest_skills` (step 10b). Export: per member after tags. Assigning a set goes through `skill_set_service.assign`, which may drop set-derived rows of another held set whose source drifted — the same as the set route; individual rows are never touched. The `skill_delivery` report change's note lists every per-skill `failed` / `conflict` entry of the delivery report (`delivery_failures`, e.g. `marker_not_written`); a landed set write whose skills were all held already records `current="unchanged"`; deploy adds one warning per member whose delivery names a failed skill (`deploy_delivery_warning`; `pending_start` is not a line) (#4130).

**Grants (trinity-enterprise#1030 CP2)**: `services/system_apply/grants.py` owns `grants:` — `read_member` (`db.list_agent_capabilities`, into `ApplyMemberState.grants`), `plan` (via `_plan_grants`; a write only when `ApplySnapshot.grant_writer`, i.e. `dependencies.is_interactive_admin(current_user)`, else the `grant_requires_interactive_admin` report), `summarize` (`ApplyPlan.summary["grants"]` → `SystemApplyResponse.summary` plus the one warning line), `run` (`_run_op` kind `grant`, last in `_APPLY_OP_PHASES`; `capability_grant_service.set_grant(name, cap, True, actor)` then the shared `audit_grant_change`), `deploy` / `deploy_hold_back_warning` (deploy step 10c and the dry-run preview). Before steps 10a and 10b, a deploy under an agent key holding `skills.manage` writes one `capability_used` row per created member with gates, skills or sets (trinity-enterprise#871, [self-change-grants.md](self-change-grants.md)). The gate itself is `dependencies.assert_interactive_admin`, which the two capability-grant routes (`routers/agent_config.py`, `routers/skills.py`) also call after `Depends(require_admin)`. Export: per member after skills.

**Gates (trinity-enterprise#1030 CP3)**: `services/system_apply/gates.py` owns `gates:` — `read_member` (`db.list_agent_skill_gates`, every row, into `ApplyMemberState.gates`), `plan` (via `_plan_gates` for created and managed members; each declared gate through `skill_gate_map_service.validate_gate_changes`, the public validator `set_gate` itself calls, so a refusal is the same blocker code the write would give; `gate_missing` / `gate_differs` writes with ent#881's `approver_reason` as the `note`; `gate_undeclared` report, never a clear), `summarize` (`ApplyPlan.summary["gates"]`), `run` (`_run_op` kind `gate_set`, step `gates`, BEFORE `skill_assign` in `_APPLY_OP_PHASES`; `skill_gate_map_service.set_gate(..., ctx=gate_context(user, trigger="apply"))`; a reachability warning from the write becomes a per-member report, and `marker_not_written` the `gate_marker_not_written` report — the deploy loop warns for it too, #4130), `export_member` (`set` rows only), `deploy` / `deploy_hold_back_warning` (deploy step 10a, before the skills step 10b, and the dry-run preview; `dependencies.capability_refusal(skills.manage)` is the T8 gate). Export: per member after grants. A `role:` approver on a member created in the same run is refused (`unknown_role` / `approver_unavailable`): the member has no roster yet, and person seats are report-only, so nothing in the run can seed one. trinity-enterprise#1043: `read_held_skills` (`db.get_agent_skill_names`, casefolded, into `ApplyMemberState.skill_names`, read beside the gates) lets `plan` stamp each `gate_set` op with `held` and the gate in force (`live`, the `_public` shape); when `attempt` returns False on a held op, `run` → `_held_skill_not_gated` appends the consequence to `out.failed[-1].reason` (the `<code>:` prefix stays), adds the per-member report `skill_runs_ungated` (`live` None) or `previous_gate_stands` (`current` = the live gate) to `out.extra_changes`, and for an ungated skill appends one line to `out.warnings`, which `_apply_report` merges after the plan's held-back grant and seat lines. trinity-enterprise#1068: `read_apply_snapshot` reads the ops setting `apply_unassign_on_failed_gate` (default true) once into `ApplyPlan.unassign_on_failed_gate`, and `read_held_via_sets` (`skill_set_service.via_sets_map`) beside the held skills; `plan` stamps each `gate_set` op with `unassign` and `held_via_sets` and joins the consequence to the change's `note` (`_consequence_note`). On a failed held op, `run` → `_unassign_held_skill` first: switch off or `live` set → the ent#1043 report; held through a set → the report `skill_held_via_set` plus the ent#1043 report (**a set-held skill stays report-only**); else it re-reads the gate row under the lease (`_gate_row_stored`: stored → nothing unassigned, the reason says so; unreadable → report) and makes a second `attempt(..., "skills", unassign, key=skill)` through `skill_assignment_service.unassign_and_remove(keep_set_held=True)` — the unassign route's own sequence (retained-via-set check, row delete, `_remove_unassigned_skills`, broadcast, `sync_gates`). Landed → the failure's reason names the unassign, the member gets the `write` change `skill_unassigned_gate_failed` (field `skills`), one warning line says unassigned, and `summary.build(extra_changes=...)` counts it in `skills.write` by the landed-key rule. Removal not `completed` → the reason says the package removal is pending and the `skill_runs_ungated` report and warning line stay. Refused → its own `failed[]` row and the ent#1043 report. No gate is cleared on any path (the ent#1030 never-clear pin).

**Seats (trinity-enterprise#1030 CP4)**: `services/system_apply/seats.py` owns `seat:` and `person_seats:` — `parse_seat` / `parse_person_seats` (called from `parse_manifest`; shapes and email-shaped values refused by name, never echoed), `read_member` (into `ApplyMemberState.seat` / `.person_seats`; a provider error raises, so the snapshot blocks the member retryably), `plan` (via `_plan_seats(mp, state, snapshot)`; `seat_missing` / `seat_differs` writes only when `assignment_provider.seat_writer_installed()` AND the caller passes the grant gate (`seat_writer=snapshot.grant_writer`, i.e. `dependencies.is_interactive_admin`) — a writer but any other caller is the report `seat_requires_interactive_admin` — else `seat_unobserved`; person seats `seat_filled` / `seat_vacant` / `seat_unobserved` reports only — `seat_unobserved` with a "does not exist yet" note on a member apply will create, since nothing was read), `summarize` (`summary.roles.held_back` and its one warning line, appended in `resolve_apply_plan` beside the grants one), `run` (`_run_op` kind `seat_set`, last in `_APPLY_OP_PHASES`; `assignment_provider.write_seat`), `export_member` (`seat:` from `resolve_seat` when it says `holds`; with no provider, or one without `seat_for`, it raises `SeatUnobserved` and the export names `seat of <member>` in its `# unobserved:` line, as a failed read does), `deploy` / `deploy_hold_back_warning` (deploy step 10d and the dry-run preview; behind the grant phase's gate, `dependencies.is_interactive_admin` — any other caller, an agent key included, is held back with `seats_require_interactive_admin` and nothing is written). The core judges the principal before `write_seat`; the `created_by` it passes is the username, attribution only, and a provider never re-judges from it. The provider hooks are `set_seat` and `person_seat_status` on `services/assignment_provider.py`, read through `getattr` (`seat_writer_installed`, `person_seat_reader_installed`, `write_seat`, `resolve_person_seat`).

**The instance member's seat (trinity-enterprise#1174)**: `parse_person_seats` accepts `holder: member` (primary only, one per agent). `member_entry(cfg)` returns that entry only when `assignment_provider.member_seat_writer_installed()`; `read_member` skips it and `read_member_seat` fills `ApplyMemberState.member_seat` — in `read_apply_snapshot` for a managed member and for one apply will create (Docker readable); a provider error is the retryable `member_reads_unavailable`. `_plan_seats` passes `member=` and `member_writer=_member_writer(state, snapshot)` (`snapshot.grant_writer`, or `snapshot.member_writer` = `dependencies.can_seat_member` on a member being created or owned by the caller); `_plan_member_seat` emits the `member_seat_set` op or one report (`seat_filled` / `member_seat_differs` / `member_not_recorded` / `entitlement_missing` — the note names the provider's entitlement, passed through `resolve_member_seat` as `entitlement_missing:<name>`; OSS names none / `seat_requires_interactive_admin` / `seat_unobserved`). `_run_op` → `seats.run_member` → `assignment_provider.write_member_seat`; a landed change is audited by `_audit_member_seat`, and a new share broadcasts the share route's `agent_shared` event through `routers.sharing.manager` with identifiers only (`{name}`, #918) so rosters refresh. Create mode (`seats.deploy`) never reads or writes `holder: member` (pinned). Tests: `tests/unit/test_ent1174_member_seat.py`, `tests/unit/test_ent1174_journey.py` (skips without the private submodule).

**Declared-only members (trinity-enterprise#1030 CP5)**: `SystemAgentConfig.deploy` (`parse_manifest` refuses a non-boolean). `validate_manifest` refuses explicit edges and `folders:` naming one, warns for presets, and adds one warning per declared-only member naming every other key it carries (`_DECLARED_ONLY_IGNORED_KEYS`) — parsed, never applied or reported. `read_apply_snapshot` classifies a `deploy: false` member before any gate: `ApplyMemberState.declared_only`, `.live` (the same global `taken` predicate) and `.template_in_catalog` (`_template_in_catalog`), then nothing else. `resolve_apply_plan` → `_plan_declared_only` (verdict `declared_only`, reports only, no op) and `_desired_edges` over deployed members only; the executor's `exists` set leaves declared-only members out. `deploy_manifest` resolves names over deployed members only and adds one `warnings` line listing the skipped names, plus `SystemDeployResponse.agents_declared_only` on every branch; when every member is declared-only it raises the named 400 `nothing_to_deploy` (dry run and real) after name resolution (#4130). The executor's step 5 (`restart_required` re-read) skips declared-only members, and `_apply_report` gives them `applied: None` (#4130). `export_manifest` always prepends `DECLARED_ONLY_EXPORT_HEADER`.

**Summary and `unobserved` (trinity-enterprise#1030 CP6)**: `services/system_apply/summary.py` — `GROUP_FIELDS` (group → change fields), `member_unobserved(mp)` (into `ApplyMemberPlan.unobserved` → `SystemApplyMember.unobserved`) and `build(members, extras=…, landed=…)` (into `ApplyPlan.summary`, called at the end of `resolve_apply_plan`; `_apply_report` rebuilds it on a real run with `landed=ApplyOutcome.landed` — `(member, step, key)` of each write `attempt()` saw land, `key` being what the write wrote (the skill, set, gate's skill, capability, seat, edge target, tag) — so `write` counts a change only when a write of its own key landed (two sets on one member with one held count 1); the same key names the write in `failed[].key`, and with `landed=set()` on a refused run; `report` / `unobserved` stay plan counts (#4130); `grants.held_back` comes from `apply_grants.summarize`, which still owns the held-back warning line). Deploy's dry run adds `_configured_preview(cfg)` counts to each `agents_to_create` entry that declares a group; `src/frontend/src/components/systems/ManifestPreview.vue` → `configuredLine` renders them as one line (`data-testid="manifest-configured-line"`), pinned by `src/frontend/tests/unit/manifestPreviewConfiguredLine.mount.spec.js`.

### Router Layer (`src/backend/routers/systems.py`)

> **ent#124 (2026-07-24):** the full deploy orchestration (parse → validate →
> resolve → create loop → prompt → config phases → start) now lives in
> `services/system_service.py::deploy_manifest(manifest_yaml, current_user,
> request=None, *, dry_run, strict, create_agent_fn=None)` — the router below
> is a thin HTTP wrapper: it calls `deploy_manifest` and maps
> `status == "failed"` to a 500 `JSONResponse` (everything else, including
> HTTPException 400/strict-abort propagation, passes through unchanged).
> `create_agent_fn=None` lazily resolves the `routers/agents.py`
> `create_agent_internal` FACADE (which injects `ws_manager`), so
> `agent_created` WebSocket broadcasts are preserved on every deploy path.
> The pseudocode below documents the orchestration behavior wherever it lives;
> read `deploy_manifest` for the current line numbers.

#### POST /api/systems/deploy (Lines 31-196)
```python
@router.post("/deploy", response_model=SystemDeployResponse)
async def deploy_system(
    body: SystemDeployRequest,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """
    Deploy a multi-agent system from YAML manifest.

    This is a "recipe" deployment - agents become independent after creation.
    """
```

**Deployment Flow** (best-effort by default, trinity-enterprise#125):
```
1. parse_manifest(body.manifest) -> SystemManifest
   └─ Raises ValueError on YAML syntax error or missing required fields
   └─ ORG-001 Phase 4: Parses default_tags, system_view, per-agent tags

2. validate_manifest(manifest) -> warnings
   └─ Raises ValueError on validation failure (invalid names, templates, permissions)
   └─ ORG-001 Phase 4: Validates tag format and system_view.name

3. resolve_agent_names(manifest.name, manifest.agents) -> (agent_names, name_warnings)
   └─ Returns {short_name: final_name} mapping and conflict warnings

4. If dry_run=True:
   └─ Preflight templates/resources and resolve schedule previews (validating cron + timezone, #4895)
   └─ Return preview: {status: "valid" | "invalid", agents_to_create: [...], failed: [...], warnings: [...]}
   └─ prompt_updated = manifest.prompt AND the caller passes assert_admin; a
      non-admin with a prompt gets the prompt_requires_admin warning (#4025)

5. Create agents — BEST-EFFORT loop (trinity-enterprise#125):
   For each agent in manifest.agents:
     a. Build AgentConfig(name=final_name, template, resources)
     b. create_agent_internal(config, current_user, request, skip_name_sanitization=True)
     c. Success → append to created_agents
     d. Failure → _failure_reason(exc) normalizes (dict detail → 'error' field,
        credential-sanitize + URL-userinfo redact + 500-char truncate — learnings
        2026-07-14: git errors embed PAT-bearing remote URLs) and appends a
        SystemDeployFailure {name, short_name, template, reason, status_code}.
        Only an HTTPException's detail, a ValueError's validation text and an
        apply step's `_Refused` keep their words; any other exception is
        reported as `<Class> — details in backend logs`, its text logged masked,
        because the report is the body of the 500 when every member fails
        (abilityai/trinity#4284).
        Each failed create self-cleans via crud.py's own rollback (#1484).
     e. strict=True → abort on first failure instead, re-raising with the
        ORIGINAL status code (4xx no longer flattened to 500) and detail
        {error: "Deployment failed", failed_at, created, reason}

6. Total failure (created == [], not dry_run):
   └─ status="failed"; HTTP 500 with the FULL report as the body (JSONResponse)
      so code-only callers (curl -f) don't read it as success
   └─ Skips prompt write, all config phases, system view, and start

6b. Update trinity_prompt (if manifest.prompt AND ≥1 agent created AND the
    caller passes assert_admin, the settings route's own gate):
   └─ db.set_setting("trinity_prompt", manifest.prompt)
   └─ Moved post-loop (trinity-enterprise#125) so a totally-failed deploy
      never mutates the platform-wide prompt
   └─ Any other caller the route admits (a creator, an agent key holding
      agents.manage, even one an admin owns) gets the fleet, prompt_updated=false
      and a `prompt_requires_admin:` warning (#4025). One predicate,
      `_caller_passes_admin_gate`, serves deploy and apply. No warning when the
      stored prompt already equals the manifest's (apply's `unchanged`).

6c. Survivor scoping + partial warnings:
   └─ created_map = agent_names filtered to created agents; all config phases
      below receive created_map (the config fns skip missing short_names)
   └─ Partial → warning: re-deploying this manifest creates _N-suffixed
      duplicates of already-created agents (converge: trinity-enterprise#124)
   └─ orchestrator-workers preset with failed orchestrator → warning:
      workers have no inter-agent permissions, system may be non-functional

7. Configure shared folders (guarded — failure degrades to a warning):
   └─ configure_folders(created_map, manifest.agents) -> folders_configured

8. Configure permissions (if manifest.permissions; guarded):
   └─ configure_permissions(created_map, manifest.permissions, current_user.username) -> permissions_count

9. Create schedules (guarded):
   └─ create_schedules(created_map, manifest.agents, current_user.username) -> schedules_count

10. Configure tags (ORG-001 Phase 4; guarded):
    └─ configure_tags(manifest.name, created_map, manifest.agents, manifest.default_tags) -> tags_count
    └─ Applies: system_name tag + default_tags + per-agent tags
    └─ All tags normalized (lowercase, deduplicated)

11. Create System View (ORG-001 Phase 4, if manifest.system_view):
    └─ create_system_view(manifest.name, manifest.system_view, manifest.default_tags, current_user.id) -> system_view_id
    └─ Filter tags: system_name + default_tags
    └─ View appears in Dashboard sidebar (self-guards: returns None on error)

12. Start all agents:
    └─ start_all_agents(created_agents) -> start_results
    └─ Count agents_started and agents_failed (start failures stay warnings)

13. Return response:
    └─ {status: "deployed" | "partial", system_name, agents_created, prompt_updated,
        permissions_configured, schedules_created, tags_configured,
        system_view_created, warnings, failed: [SystemDeployFailure]}
```

Steps 7–10 are individually wrapped (trinity-enterprise#125): once agents exist, a
config-phase exception appends a sanitized warning and the deploy report is still
returned — it never converts a partial success into an opaque 500.

**Response status contract** (trinity-enterprise#125):
| status | Meaning | HTTP |
|--------|---------|------|
| `valid` | dry_run validation passed | 200 |
| `deployed` | all agents created | 200 |
| `partial` | some agents failed; survivors deployed + configured | 200 |
| `failed` | zero agents created | 500 (full report body) |

`SystemDeployRequest.strict` (default false) restores legacy abort-on-first-error.
Callers must check `status`/`failed[]`, not just the HTTP code.

**Error Handling**:
- YAML parse error - 400 with ValueError message
- Validation error - 400 with ValueError message
- Agent creation failure (default) - collected into `failed[]`, deploy continues
- Agent creation failure (strict=true) - abort with the failure's original status
  code, detail {error, failed_at, created, reason}
- Config-phase failure after creation - warning appended, report still returned
- Unexpected error outside the guarded phases - 500 with error message

**Failure entry** (`SystemDeployFailure`, models.py):
```json
{
  "name": "my-system-worker2",
  "short_name": "worker2",
  "template": "github:invalid/repo",
  "reason": "Failed to validate GitHub repository access (GitHubError, HTTP 503 — details in backend logs)",
  "status_code": 502
}
```

**Known redeploy caveat**: a redeploy after partial failure `_N`-suffixes every
already-created agent (resolve_agent_names conflict handling), and a create that
failed after volume creation can 409 on the same name until the orphan-volume
sweep reclaims it (#1667 guard; the 409 reason carries the `docker volume rm`
remediation verbatim). Idempotent converge (`on_conflict: skip`) is deferred to
trinity-enterprise#124.

#### POST /api/systems/apply (trinity-enterprise#695)
```python
@router.post("/apply", response_model=SystemApplyResponse, dependencies=[Depends(require_person)])
async def apply_system(body: SystemApplyRequest, request: Request,
                       current_user: User = Depends(require_role("creator"))):
    result = await apply_manifest(body.manifest, current_user, request, dry_run=body.dry_run)
    if not result.dry_run and result.status in ("applied", "partial", "failed"):
        await platform_audit_service.log(...)            # CONFIGURATION / system_apply; a failure is a warning
        for name in result._tags_written:                 # thin trigger, identifiers only (#918)
            await tags_router._broadcast_tags_changed(name)
    if result.status == "refused":                       # 503 if every blocker is retryable, else 409
        return JSONResponse(status_code=503 or 409, content=result.model_dump())
    if result.status == "failed":
        return JSONResponse(status_code=500, content=result.model_dump())
    return result
```
- `SystemApplyRequest{manifest, dry_run: bool = True}`, `extra="forbid"`.
- `require_person`: an agent-scoped key is refused before any read (on existing agents apply
  reaches permission grants, other agents' schedules and the platform prompt).
- A refused run writes no audit row (nothing changed).

#### GET /api/systems (#4129)
```python
@router.get("")
async def list_systems(current_user: User = Depends(get_current_user)):
    """
    List deployed systems (#4129): one entry per system tag carried by an
    agent the caller can access, with the agents that carry it.
    """
```

**Response** (shape unchanged; `created_at` is now populated):
```json
{
  "systems": [
    {
      "name": "content-production",
      "agent_count": 2,
      "agents": [
        {
          "name": "content-production-orchestrator",
          "status": "running",
          "template": "github:Org/orchestrator-agent"
        },
        {
          "name": "content-production-writer",
          "status": "running",
          "template": "local:default"
        }
      ],
      "created_at": "2025-12-18T10:00:00Z"
    }
  ]
}
```

**Implementation** (the evidence rule; a name is never split at a hyphen):
- **Roster**: `get_accessible_agents(current_user)` — every name that can appear comes from it.
- **Tag read over the roster**: `db.get_tags_for_agents(names)` for the roster names only. A
  failure is a named **503** ("agent tags could not be read. Retry."), never an empty list.
- **Candidates**: every tag a roster agent carries; the tag's **members are the roster agents
  carrying it** (members ⊆ roster), so the global reads below can promote a tag the caller
  already sees but never add a name.
- **Evidence** — a candidate is listed only if one of these holds, cheapest first:
  1. a carrier is named `<tag>-*` (the `naming: prefixed` shape);
  2. `db.list_all_system_views()` holds the view deploy/apply auto-create for it (its
     `filter_tags` contain the tag and its description is
     `SYSTEM_VIEW_AUTO_DESCRIPTION.format(system_name=tag)`);
  3. `db.get_audit_entries(event_type=CONFIGURATION, target_type="system", target_id=tag)`,
     paged by 100, holds a `system_apply` row.

  A plain tag (`prod`, a manifest's `default_tags`) has none of the three and is not listed.
  A failure of the view or audit read is a second named **503** ("system views or the audit
  log could not be read. Retry."). Both 503s pass through the outer `except HTTPException`;
  anything else is the generic 500.
- **`created_at`**: the earliest member `created`, normalised to UTC ISO-Z
  (`parse_iso_timestamp` → `to_utc_iso`); `null` when no member has one.
- **Order**: newest `created_at` first, name order on a tie.
- **Cost**: tags without a carrier or view cost one audit query each per call (trinity#4143,
  a durable deploy/apply record, is the follow-up that removes it).

#### GET /api/systems/{system_name} (Lines 247-319)
```python
@router.get("/{system_name}")
async def get_system(
    system_name: str,
    current_user: User = Depends(get_current_user)
):
    """
    Get system details with all agents.

    Returns detailed information about a system including all its agents,
    permissions, folders, and schedules.
    """
```

**Response**:
```json
{
  "name": "content-production",
  "agent_count": 2,
  "agents": [
    {
      "name": "content-production-orchestrator",
      "status": "running",
      "template": "github:Org/orchestrator-agent",
      "created_at": "2025-12-18T10:00:00Z",
      "permissions": ["content-production-writer", "content-production-editor"],
      "folders": {
        "expose": true,
        "consume": true
      },
      "schedules": [
        {
          "id": 1,
          "name": "daily-planning",
          "cron_expression": "0 9 * * *",
          "message": "Create today's content plan",
          "enabled": true,
          "timezone": "UTC"
        }
      ]
    }
  ]
}
```

**Implementation**:
- Lines 264-268: Filter agents by `{system_name}-` prefix
- Lines 270-274: Return 404 if no agents found
- Lines 277-307: Enrich each agent with permissions, folders, schedules from database
- Each of the three keys below is read in its own `try` (#4128): a failed read logs a warning and omits only that key, never the other two
- Permissions via `db.get_permitted_agents()`, narrowed to the caller's accessible agents and sorted — the same targets `GET /api/agents/{name}/permissions` shows that caller
- Folders via `db.get_shared_folder_config()`, a model read by attribute (`expose_enabled` / `consume_enabled` → `{expose, consume}`); omitted when the agent has no row
- Schedules via `db.list_agent_schedules()`, each projected through `ScheduleResponse` so webhook credentials never reach the response

#### POST /api/systems/{system_name}/restart (Lines 322-384)
```python
@router.post("/{system_name}/restart")
async def restart_system(
    system_name: str,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """
    Restart all agents in a system.

    Finds all agents with the given system prefix and stops then starts them.
    Useful after configuration changes.
    """
```

**Response**:
```json
{
  "restarted": ["content-production-orchestrator", "content-production-writer"],
  "failed": []
}
```

**Implementation**:
- Lines 341-351: Filter agents by `{system_name}-` prefix, return 404 if none found
- Lines 356-373: For each agent:
  - Stop container if running via `container.stop()`
  - Start agent via `start_agent_internal(agent_name)` (triggers Trinity injection)
  - Track restarted and failed agents
- Lines 375-378: Return restarted and failed lists

#### GET /api/systems/{system_name}/manifest (Lines 387-426)
```python
@router.get("/{system_name}/manifest", response_class=PlainTextResponse)
async def get_system_manifest(
    system_name: str,
    current_user: User = Depends(get_current_user)
):
    """
    Export system as YAML manifest.

    Generates a YAML manifest from the current system configuration.
    Useful for backup, documentation, or replicating systems.
    """
```

**Response** (text/plain):
```yaml
name: content-production
description: Exported system configuration for content-production
agents:
  orchestrator:
    template: github:Org/orchestrator-agent
    resources:
      cpu: '2'
      memory: 4g
    folders:
      expose: true
      consume: true
    schedules:
    - name: daily-planning
      cron: 0 9 * * *
      message: Create today's content plan
      enabled: true
      timezone: UTC
  writer:
    template: local:default
    folders:
      expose: true
      consume: true
permissions:
  preset: full-mesh
prompt: |
  System-wide instructions for all agents...
```

**Implementation**:
- Lines 405-415: Filter agents by prefix, return 404 if none
- Line 418: Call `export_manifest(system_name, system_agents)` from service
- Line 420: Return YAML content as PlainTextResponse

#### GET /api/systems/manifests + /manifests/{manifest_id} (ent#126)

The read-only bundled-manifest catalog backing the install surface's "pick a bundled
manifest" source. Both are `require_role("creator")` — mirroring `POST /deploy`, since the
catalog exists only to feed it — and both reject connector principals. Thin routers over
`system_service.list_bundled_manifests()` / `read_bundled_manifest(id)`; **not** exported
over MCP (Invariant #13): this is a UI affordance, and `deploy_system` already exists there.

```
GET /api/systems/manifests        → [BundledManifestSummary]   (200 always; see fail-soft)
GET /api/systems/manifests/{id}   → BundledManifestDetail      (400 malformed id, 404 unknown)
```

**Root**: `TRINITY_MANIFESTS_DIR`, read **at call time**, defaulting to the bundled
`config/manifests/` — already bind-mounted `:ro` into the backend in both compose files. The
var is wired into `docker-compose.yml`, `docker-compose.prod.yml` and `.env.example` (prod
compose launches standalone, so dev-only wiring would not carry over — the #1056 packaging
class).

**`valid` = parse + validate + the dry-run's own template/resource/schedule preflight.** Not
parse-only: `parse_manifest` alone accepts invalid agent names, unsupported template prefixes
and bogus presets, so a parse-only check would advertise an undeployable manifest as valid.
The field is named `valid` only because all three ran; if it is ever reduced to parsing,
rename it `parseable`.

**Fail-soft per file.** An unreadable / oversized / invalid manifest is listed with
`valid: false` and a short `reason` — never a 500 for the whole catalog, because one bad file
must not hide the others. Every `reason` leaves through `_failure_reason`, the same exit point
the deploy report's `failed[].reason` uses (credential-sanitized, URL-userinfo redacted,
length-capped) — PyYAML parse errors **echo the offending source line**, and a joined list of
blockers grows with the manifest, so both the individual reasons and their join are capped.

**Path confinement on `{manifest_id}` is layered** — no single check is load-bearing:

| Layer | Guards against |
|-------|----------------|
| Character allowlist | Separators, NUL, control bytes |
| **Explicit** reject of `""` / `.` / `..` / embedded `..` | Traversal — the regex does **not** reject these; `.` is inside its character class |
| Length cap | Overlong ids |
| Suffix appended by us | Reading arbitrary file types |
| `resolve()` + `is_relative_to(base)` | A symlink whose target escapes the directory |
| `entry.is_symlink()` on the **unresolved** entry | A symlink whose target stays *inside* the directory — checked pre-`resolve()`, because `resolve()` has already erased the link. Parity with `list_bundled_manifests`, which skips symlinks outright; without it a symlink is invisible in the catalog yet readable by id, and "not listed" stops meaning "not served" |

**Reads open once**, with `O_NOFOLLOW`, and `fstat` **that descriptor**, capping at
`MANIFEST_MAX_BYTES + 1`. `config/manifests` is a host bind mount, so a stat-then-read
sequence has a real swap window.

### Agent Creation Integration

System deployment reuses existing agent creation logic via `create_agent_internal()` from `src/backend/routers/agents.py`.

**create_agent_internal()** (in agents.py - see agent-lifecycle.md for details):
```python
async def create_agent_internal(
    config: AgentConfig,
    current_user: User,
    request: Request,
    skip_name_sanitization: bool = False  # True for system deployment
) -> AgentStatus:
    """
    Internal function to create an agent.

    Used by:
    - POST /api/agents endpoint
    - POST /api/systems/deploy endpoint

    Steps:
    1. Validate/sanitize name (skipped if skip_name_sanitization=True)
    2. Load template configuration (github: or local:)
    3. Resolve credentials
    4. Create Docker container with volumes, env vars, labels
    5. Create MCP API key for agent
    6. Register ownership in database
    7. Grant default permissions
    8. WebSocket broadcast "agent_created"
    9. Audit log
    """
```

**Key Parameters for System Deployment**:
- `skip_name_sanitization=True` - Names already validated by manifest validation
- `config.template` - From manifest agent config (github: or local:)
- `config.resources` - From manifest agent config (or default {"cpu": "2", "memory": "4g"})

## Request Flow

### Phase 1: Dry Run (Validation Only)

**Request**:
```http
POST /api/systems/deploy
Content-Type: application/json
Authorization: Bearer eyJ0eXAiOiJKV1QiLCJhbGc...

{
  "manifest": "name: test-system\nagents:\n  worker:\n    template: local:default",
  "dry_run": true
}
```

**Flow**:
```
1. API receives request → deploy_system() handler
2. parse_manifest(yaml_str) → SystemManifest
3. validate_manifest(manifest) → warnings: List[str]
4. resolve_agent_names("test-system", {"worker": ...})
   → ({"worker": "test-system-worker"}, warnings)
5. Return preview (no agents created)
```

**Response** (200 OK):
```json
{
  "status": "valid",
  "system_name": "test-system",
  "agents_created": [],
  "agents_to_create": [
    {
      "name": "test-system-worker",
      "short_name": "worker",
      "template": "local:default"
    }
  ],
  "prompt_updated": false,
  "warnings": []
}
```

### Phase 2: Actual Deployment

**Request**:
```http
POST /api/systems/deploy
Content-Type: application/json
Authorization: Bearer eyJ0eXAiOiJKV1QiLCJhbGc...

{
  "manifest": "name: my-system\nprompt: Custom instructions\nagents:\n  worker:\n    template: local:default\n    folders:\n      expose: true\n      consume: true\n    schedules:\n      - name: daily\n        cron: '0 9 * * *'\n        message: 'Daily task'\npermissions:\n  preset: none",
  "dry_run": false
}
```

**Flow**:
```
1. Parse & validate manifest
2. Resolve agent names: {"worker": "my-system-worker"}

3. Update trinity_prompt:
   db.set_setting("trinity_prompt", "Custom instructions")
   → INSERT INTO system_settings (key, value, updated_at)
      VALUES ('trinity_prompt', 'Custom instructions', datetime('now'))
      ON CONFLICT(key) DO UPDATE SET value = ?, updated_at = datetime('now')

4. Create agent:
   AgentConfig(
     name="my-system-worker",
     template="local:default",
     resources={"cpu": "2", "memory": "4g"}
   )
   → create_agent_internal() →
     - Create Docker container
     - Register in agent_ownership table
     - WebSocket broadcast "agent_created"

5. Configure folders:
   db.upsert_shared_folder_config(
     agent_name="my-system-worker",
     expose_enabled=True,
     consume_enabled=True
   )

6. Configure permissions (preset: none):
   db.set_agent_permissions("my-system-worker", [], current_user.username)
   → DELETE FROM agent_permissions WHERE source_agent = 'my-system-worker'

7. Create schedules:
   schedule = ScheduleCreate(
     name="daily",
     cron_expression="0 9 * * *",
     message="Daily task",
     enabled=True,
     timezone="UTC"
   )
   db.create_schedule("my-system-worker", current_user.username, schedule)
   → INSERT INTO agent_schedules (next_run_at calculated)
   # Dedicated scheduler syncs within 60s and adds APScheduler job

8. Start agent:
   start_agent_internal("my-system-worker")
   → container.start()
   → inject_trinity_meta_prompt(agent_name, custom_prompt="Custom instructions")
     → POST http://agent-my-system-worker:8080/inject-trinity
        {"custom_prompt": "Custom instructions"}

9. Audit log:
   log_audit_event(
     event_type="system_deployment",
     action="deploy",
     user_id=current_user.username,
     ip_address=request.client.host,
     result="success",
     details={
       "system_name": "my-system",
       "agents_created": ["my-system-worker"],
       "agents_started": 1,
       "prompt_updated": True,
       "permissions_configured": 0,
       "schedules_created": 1,
       "folders_configured": 1
     }
   )
```

**Response** (200 OK):
```json
{
  "status": "deployed",
  "system_name": "my-system",
  "agents_created": ["my-system-worker"],
  "prompt_updated": true,
  "permissions_configured": 0,
  "schedules_created": 1,
  "tags_configured": 2,
  "system_view_created": null,
  "warnings": []
}
```

**Response with System View** (200 OK):
```json
{
  "status": "deployed",
  "system_name": "content-production",
  "agents_created": ["content-production-orchestrator", "content-production-writer"],
  "prompt_updated": true,
  "permissions_configured": 2,
  "schedules_created": 2,
  "tags_configured": 8,
  "system_view_created": "sv_abc123xyz",
  "warnings": []
}
```

### Phase 3: Permission Presets

#### Full-Mesh Example

**Manifest**:
```yaml
name: collab-system
agents:
  agent1:
    template: local:default
  agent2:
    template: local:default
  agent3:
    template: local:default
permissions:
  preset: full-mesh
```

**Permission Configuration Flow**:
```
configure_permissions(
  agent_names={"agent1": "collab-system-agent1", "agent2": "collab-system-agent2", "agent3": "collab-system-agent3"},
  permissions=SystemPermissions(preset="full-mesh"),
  created_by="user@example.com"
)

For agent1:
  targets = ["collab-system-agent2", "collab-system-agent3"]
  db.set_agent_permissions("collab-system-agent1", targets, "user@example.com")

For agent2:
  targets = ["collab-system-agent1", "collab-system-agent3"]
  db.set_agent_permissions("collab-system-agent2", targets, "user@example.com")

For agent3:
  targets = ["collab-system-agent1", "collab-system-agent2"]
  db.set_agent_permissions("collab-system-agent3", targets, "user@example.com")

Returns: 6 (total permissions configured)
```

#### Orchestrator-Workers Example

**Manifest**:
```yaml
name: workflow-system
agents:
  orchestrator:
    template: github:Org/orchestrator
  worker1:
    template: local:default
  worker2:
    template: local:default
permissions:
  preset: orchestrator-workers
```

**Permission Configuration Flow**:
```
orchestrator = "workflow-system-orchestrator"
workers = ["workflow-system-worker1", "workflow-system-worker2"]

# Grant orchestrator → all workers
db.set_agent_permissions(orchestrator, workers, created_by)

# Clear worker permissions
db.set_agent_permissions("workflow-system-worker1", [], created_by)
db.set_agent_permissions("workflow-system-worker2", [], created_by)

Returns: 2 (permissions configured for orchestrator)
```

#### Explicit Permissions Example

**Manifest**:
```yaml
name: pipeline-system
agents:
  manager:
    template: local:default
  analyst:
    template: local:default
  reporter:
    template: local:default
permissions:
  explicit:
    manager:
      - analyst
      - reporter
    analyst:
      - reporter
    reporter: []
```

**Permission Configuration Flow**:
```
# First, clear default permissions for all agents
db.set_agent_permissions("pipeline-system-manager", [], created_by)
db.set_agent_permissions("pipeline-system-analyst", [], created_by)
db.set_agent_permissions("pipeline-system-reporter", [], created_by)

# Then apply explicit rules
db.set_agent_permissions(
  "pipeline-system-manager",
  ["pipeline-system-analyst", "pipeline-system-reporter"],
  created_by
)

db.set_agent_permissions(
  "pipeline-system-analyst",
  ["pipeline-system-reporter"],
  created_by
)

db.set_agent_permissions(
  "pipeline-system-reporter",
  [],
  created_by
)

Returns: 3 (total permissions configured)
```

### Phase 4: Apply (trinity-enterprise#695)

```
POST /api/systems/apply {manifest, dry_run?=true}       [require_role("creator") + require_person]
  ├─ parse_manifest + validate_manifest                  create's own; every named 400, `agents: {}` included
  ├─ read_apply_snapshot → resolve_apply_plan            reads, then pure; a failed read is a retryable blocker
  ├─ dry_run → 200 valid | invalid                       no fleet-state write, no lock key
  ├─ blockers → 409 | 503 refused                        no fleet-state write, no lock key
  ├─ SingleFlightLock("system_apply:<name>", 900 s)      busy → apply_in_progress; no Redis → apply_lock_unavailable
  │    └─ ApplyLeaseKeeper renews every 300 s (atomic compare-and-expire); any result but owned stops the run
  ├─ read_apply_snapshot → resolve_apply_plan again      a blocker found only now → refused, lock released
  ├─ confirm ownership → execute_apply_plan
  │    create absent members → tag each with the system tag at once
  │    → tags → edges → folders → resource overrides → schedules (a created member's re-read first)
  │    → prompt (admin) → view → start the created members one at a time
  ├─ atomic release
  └─ 200 applied | partial · 500 failed                  one audit row; `agent_tags_changed` per tagged member
```

Re-applying an unchanged manifest writes nothing and reports every member `unchanged` (AC1).
An existing member is never stopped, recreated, renamed or restarted; a member created in the
same run is started by the platform's own start path, which may recreate it once to take a
declared resource its template overrode (the same path create mode's start takes for folder
drift). Weak evidence — any member matched to the system by its name only — is refused by name
before any write, with a remedy for each kind (AC5).

## MCP Tools Layer

### Tool Definitions (`src/mcp-server/src/tools/systems.ts`)

All tools support MCP API key authentication when `requireApiKey=true` in server config.

#### deploy_system
```typescript
{
  name: "deploy_system",
  description: "Deploy a multi-agent system from a YAML manifest... " +
    "Deploy is best-effort: check `status` ('deployed' | 'partial' | 'failed') " +
    "and `failed[]` in the response. Pass strict: true to restore abort-on-first-error.",
  parameters: z.object({
    manifest: z.string().describe("YAML manifest as a string..."),
    dry_run: z.boolean().optional().describe("If true, validates without creating agents"),
    strict: z.boolean().optional().describe("Abort on first agent-create failure (legacy)")
  }),
  execute: async ({ manifest, dry_run, strict }, context?) => {
    const apiClient = getClient(context?.session);   // a missing key still throws
    try {
      const response = await apiClient.request("POST", "/api/systems/deploy", {
        manifest,
        dry_run: dry_run || false,
        strict: strict || false
      });
      return JSON.stringify(response, null, 2);      // every 2xx, verbatim
    } catch (error) {
      return deployFailure(error, context, !dry_run); // #4027, #4250
    }
  }
}
```

On a total failure the backend answers HTTP 500 with the report as the body
(trinity-enterprise#125). `deployFailure` returns that report AS the result, with
`http_status: 500` and `success: false` added, rather than letting the client's
`ApiError` reach the caller as a thrown tool error (#4027). It shares
`bodyAsResult` with `apply_system`: every non-2xx JSON object body (a 400 manifest
error, a `strict` abort with its `created[]`, a 401, a 422) comes back the same
way, and anything else as `{success: false, http_status, detail}`. A 403 is stamped
`denied` through `accessDenied`; every other failure is stamped `failed` through
`audit.ts::toolFailed` (`HTTP 500: status 'failed'`). A missing API key or a lost
connection, which carry no HTTP status, still throw.

A real run whose 5xx cannot say whether members were created (a proxy's 502/504, the
backend's catch-all 500) also carries `outcome_unknown: true` and a `note` that says to
run a dry run before deploying again, and is marked `unsure` on the result; its audit row
stays `success: false` (#4250). The `failed` report, a `strict` abort (its `created[]`
names the members), every 4xx and a dry run keep their shape.

#### apply_system
The reconcile verb (trinity-enterprise#695), proxying `POST /api/systems/apply`. A NEW tool
rather than a `mode` argument on `deploy_system`: a released `deploy_system` has no `mode` in
its schema, so `mode: "apply"` sent to an older instance would be dropped and run create
(suffixing the fleet), while an unknown tool name fails closed. `deploy_system`'s request and
2xx results are unchanged; its non-2xx answers return since #4027 (above).
```typescript
{
  name: "apply_system",
  parameters: z.object({
    manifest: z.string(),            // the same YAML deploy_system takes
    dry_run: z.boolean().optional()  // defaults to TRUE
  }),
  execute: async ({ manifest, dry_run }, context?) => {
    const preview = dry_run ?? true;           // opposite of deploy_system's `|| false`
    try {
      const apiClient = getClient(context?.session);  // inside the try: a missing key is returned
      const response = await apiClient.request("POST", "/api/systems/apply", {
        manifest,
        dry_run: preview
      });
      return JSON.stringify(response, null, 2);
    } catch (error) {
      return applyFailure(error, context);     // never throws
    }
  }
}
```

`applyFailure` is a deliberately thin mapping, so a status-code change in the backend apply
contract cannot silently break the tool:

| Backend answer | Tool result | Audit row |
|---|---|---|
| 2xx | the body, verbatim | `success: true`, whatever the report's own `status` (`invalid`, `partial`) |
| 404 / 405 (no apply route: an older build) | `{success: false, not_available: true, http_status, error, detail}`; `error` says not to fall back to `deploy_system` | `success: false`, no `denied`; `error: "HTTP <s>: apply route absent (not_available)"` (#4026) |
| 403 | `{success: false, not_permitted: true, http_status: 403, error, detail}` through `access.ts::accessDenied`; hint "apply is human-only: run it with a person's credential" | `success: false, denied: true` (#2807) |
| any other non-2xx with a JSON object body (the 409 / 503 / 500 apply reports, 400, 401, 422) | that body AS the result, plus `http_status` and `success: false`, so `status`, `blockers[]` and `failed[]` arrive intact | `success: false`, no `denied`, stamped through `audit.ts::toolFailed` (#4026); `error` is `HTTP <s>: status '<report status>'`, else `HTTP <s>: <string detail>` (capped at 200 characters), else `HTTP <s>` (`httpAuditReason`, through the `bodyAsResult` that `deploy_system` shares, #4027) |
| a JSON scalar, array or null, or a non-JSON body | `{success: false, http_status, detail}` (the raw value) | `success: false`, no `denied`; `error: "HTTP <s>"` (the raw body never reaches the row) |
| no HTTP status (missing API key, transport failure) | `{success: false, error}`, plus a `note` on a real run whose request went out (writes may have landed; run a dry run, then re-apply) | `success: false`, no `denied`; `error` is the client error, plus ` (real run, outcome unknown)` when the request went out |

Policy row in `access.ts`: `kind: "none"` (a manifest, not an agent target; the backend enforces
the per-member manage checks and refuses every non-person key), and the tool's own `canAccess`
shows it to `user`-scoped (person) sessions only. With API-key auth on, each call
builds a client on the server's configured backend URL carrying the calling session's own key.
Tests: `src/mcp-server/src/tools/systems.apply.test.ts`, always through the registered,
audit-wrapped tool: over the real MCP transport; a keyless session (which that transport's
authentication refuses first) in-process through FastMCP's own session; and the other-hostname
case in-process by choice, so its https DNS origin needs no network (`fetch` stubbed).

#### list_systems (Lines 105-133)
```typescript
{
  name: "list_systems",
  description: "List all deployed systems with their agents...",
  parameters: z.object({}),
  execute: async (_params, context?) => {
    const apiClient = getClient(context?.session);
    const response = await apiClient.request("GET", "/api/systems");
    return JSON.stringify(response, null, 2);
  }
}
```

#### restart_system (Lines 138-167)
```typescript
{
  name: "restart_system",
  description: "Restart all agents belonging to a system...",
  parameters: z.object({
    system_name: z.string().describe("System prefix to restart...")
  }),
  execute: async ({ system_name }, context?) => {
    const apiClient = getClient(context?.session);
    const response = await apiClient.request(
      "POST",
      `/api/systems/${encodeURIComponent(system_name)}/restart`
    );
    return JSON.stringify(response, null, 2);
  }
}
```

#### get_system_manifest (Lines 172-202)
```typescript
{
  name: "get_system_manifest",
  description: "Generate a YAML manifest for a deployed system...",
  parameters: z.object({
    system_name: z.string().describe("System prefix to export...")
  }),
  execute: async ({ system_name }, context?) => {
    const apiClient = getClient(context?.session);
    const yaml = await apiClient.request(
      "GET",
      `/api/systems/${encodeURIComponent(system_name)}/manifest`
    );
    return yaml;  // Returns plain YAML string
  }
}
```

**Authentication Flow** (Lines 25-38):
```typescript
const getClient = (authContext?: McpAuthContext): TrinityClient => {
  if (requireApiKey) {
    // MCP API key is REQUIRED
    if (!authContext?.mcpApiKey) {
      throw new Error("MCP API key authentication required but no API key found in request context");
    }
    // Create authenticated client with user's MCP API key
    const userClient = new TrinityClient(client.getBaseUrl());
    userClient.setToken(authContext.mcpApiKey);
    return userClient;
  }
  // Backward compatibility: use base client
  return client;
};
```

## Data Layer

### Database Operations

#### System Settings Table (Lines 524-528 in database.py)
```sql
CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
```

**Trinity Prompt Operations**:
```python
# Set trinity_prompt (upsert)
db.set_setting("trinity_prompt", prompt_value)
→ INSERT INTO system_settings (key, value, updated_at)
  VALUES ('trinity_prompt', ?, datetime('now'))
  ON CONFLICT(key) DO UPDATE SET
    value = ?,
    updated_at = datetime('now')

# Get trinity_prompt
db.get_setting_value("trinity_prompt", default=None)
→ SELECT value FROM system_settings WHERE key = 'trinity_prompt'
```

#### Agent Ownership Table
```sql
-- Check if agent exists (conflict detection)
SELECT owner_username FROM agent_ownership WHERE agent_name = ?

-- Register new agent
INSERT INTO agent_ownership (agent_name, owner_username, created_at)
VALUES (?, ?, datetime('now'))
```

#### Agent Permissions Table
```sql
-- Grant permissions (replaces existing)
DELETE FROM agent_permissions WHERE source_agent = ?
INSERT INTO agent_permissions (source_agent, target_agent, granted_by, granted_at)
VALUES (?, ?, ?, datetime('now'))

-- Clear permissions
DELETE FROM agent_permissions WHERE source_agent = ?
```

#### Shared Folders Table
```sql
-- Upsert folder config
INSERT INTO shared_folder_config (agent_name, expose_enabled, consume_enabled, updated_at)
VALUES (?, ?, ?, datetime('now'))
ON CONFLICT(agent_name) DO UPDATE SET
  expose_enabled = ?,
  consume_enabled = ?,
  updated_at = datetime('now')
```

#### Agent Schedules Table
```sql
-- Create schedule
INSERT INTO agent_schedules (
  agent_name, name, cron_expression, message, enabled, timezone,
  description, owner_username, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
```

### Docker Operations

**Container Creation** (via create_agent_internal):
```python
container = docker_client.containers.run(
    config.base_image,
    detach=True,
    name=f"agent-{config.name}",
    ports={'22/tcp': config.port},
    volumes={
        # Persistent volume mounted to agent home directory
        agent_volume_name: {
            'bind': '/home/developer',  # Agent home directory (no workspace subdirectory)
            'mode': 'rw'
        }
    },
    environment={
        'ANTHROPIC_API_KEY': '***',
        'MCP_API_KEY': '***',
        'TRINITY_BACKEND_URL': 'http://backend:8000',
        'TRINITY_AGENT_NAME': config.name
    },
    labels={
        'trinity.platform': 'agent',
        'trinity.agent-name': config.name,
        'trinity.ssh-port': str(config.port),
        'trinity.template': config.template or '',
        'trinity.owner': current_user.username
    },
    network='trinity-agent-network',
    cpu_period=100000,
    cpu_quota=int(config.resources.get('cpu', '2')) * 100000,
    mem_limit=config.resources.get('memory', '4g'),
    restart_policy={'Name': 'unless-stopped'}
)
```

> **Note**: Agent files live directly in `/home/developer` (the home directory). There is no workspace subdirectory.

**Container Start** (triggers Trinity injection):
```python
# Get trinity_prompt from database
custom_prompt = db.get_setting_value("trinity_prompt", default=None)

# Start container
container.start()

# Wait for agent-server to be ready
await wait_for_agent_server(agent_name, timeout=30)

# Inject Trinity meta-prompt with custom instructions
await inject_trinity_meta_prompt(agent_name, custom_prompt)
```

**Trinity Injection Request**:
```http
POST http://agent-{agent_name}:8080/inject-trinity
Content-Type: application/json

{
  "custom_prompt": "System-wide instructions for all agents..."
}
```

**Agent Server Response**:
```json
{
  "status": "success",
  "message": "Trinity meta-prompt injected successfully",
  "file": "/home/developer/.trinity/CLAUDE.md"
}
```

## Side Effects

### Logging

System deployment operations are logged via the standard Python logger. Detailed audit logging via `log_audit_event()` was removed in a refactoring pass - operations are now tracked via Vector log aggregation.

**Key Log Messages**:
```python
# Deployment progress (systems.py)
logger.info(f"Updated trinity_prompt for system '{manifest.name}'")
logger.info(f"Created agent '{final_name}' for system '{manifest.name}'")
logger.info(f"Configured {folders_configured} folder configs for system '{manifest.name}'")
logger.info(f"Configured {permissions_count} permissions for system '{manifest.name}'")
logger.info(f"Created {schedules_count} schedules for system '{manifest.name}'")
logger.info(f"Started {agents_started}/{len(created_agents)} agents for system '{manifest.name}'")

# Errors
logger.error(f"Failed to create agent '{final_name}': {e.detail}")
logger.error("System deployment failed: %s", masked_traceback(e))  # scrubbed traceback, not exc_info (#4284)
```

**Note**: Audit logging could be re-added if required for compliance. The infrastructure exists via `log_audit_event()` in the codebase but is not currently used in systems.py.

### WebSocket Broadcasts

**Agent Creation** (via create_agent_internal):
```python
await manager.broadcast({
    "event": "agent_created",
    "data": {
        "name": agent_name,
        "type": agent_type,
        "status": "running",
        "port": ssh_port,
        "created": created_timestamp,
        "resources": resources,
        "container_id": container_id,
        "template": template
    }
})
```

**Frontend Handling** (agents.js store):
```javascript
// Listen for WebSocket events
socket.on('agent_created', (data) => {
  agents.value.push(data);
  // UI auto-updates with new agent
});
```

### Trinity Prompt Injection

**Process**:
1. System manifest includes `prompt` field
2. Backend calls `db.set_setting("trinity_prompt", manifest.prompt)`
3. All agents created in the system
4. Each agent started via `start_agent_internal()`
5. Start function retrieves `trinity_prompt` from database
6. Agent-server receives injection request with `custom_prompt`
7. Agent-server updates `/home/developer/.trinity/CLAUDE.md`:

**CLAUDE.md Structure**:
```markdown
# Trinity Platform Agent

[Standard Trinity sections...]

## Custom Instructions

System-wide instructions for all agents...

[Rest of CLAUDE.md...]
```

## Agent Naming Convention

### Format
`{system}-{agent}`

**Examples**:
- `content-production-orchestrator`
- `content-production-writer`
- `workflow-system-worker1`
- `my-research-team-analyst`

### Conflict Resolution

**First Deployment**:
```
System: my-system
Agents: worker
Result: my-system-worker
```

**Second Deployment (conflict)**:
```
System: my-system
Agents: worker
Conflict: my-system-worker exists
Result: my-system-worker_2
Warning: "Agent 'my-system-worker' already exists, will create 'my-system-worker_2'"
```

**Third Deployment (multiple conflicts)**:
```
System: my-system
Agents: worker
Conflicts: my-system-worker, my-system-worker_2 exist
Result: my-system-worker_3
Warning: "Agent 'my-system-worker' already exists, will create 'my-system-worker_3'"
```

**Apply never suffixes (trinity-enterprise#695)**: `POST /api/systems/apply` never calls
`get_next_agent_name`. A declared name that exists and that the caller may manage is reconciled
in place; one that exists and the caller may not manage (or a soft-deleted or reserved name) is
refused as `member_name_unavailable`; only a free name is created. Copies left by earlier
create-mode deploys (`my-system-worker_2`) are tagged and undeclared, so apply reports them as
drift with the note "suffixed copy from an earlier create-mode deploy; apply never removes it" —
the recovery story: remove them by hand once the original is reconciled.

### System Grouping

**List Systems Endpoint** (#4129): grouped by system **tag**, never by splitting the agent
name — see "GET /api/systems" under Router Layer for the evidence rule. A `naming: bare`
system lists under its own name, and `content-writer` alone does not make a `content` system.

## Error Handling

### Validation Errors (HTTP 400)

| Error Case | Detail Message |
|------------|----------------|
| Invalid YAML syntax | `"YAML parse error: {yaml_error_details}"` |
| Empty manifest | `"Empty manifest"` |
| Missing `name` field | `"Missing required field: name"` |
| Missing `agents` field | `"Missing required field: agents (must have at least 1)"` |
| Invalid system name | `"Invalid system name '{name}': must be 1-50 chars, lowercase alphanumeric and hyphens, start/end with alphanumeric"` |
| Invalid agent name | `"Invalid agent name '{name}': must be lowercase alphanumeric and hyphens"` |
| Invalid template prefix | `"Agent '{name}': template must start with 'github:' or 'local:'"` |
| Both preset and explicit permissions | `"Cannot specify both preset and explicit permissions"` |
| Wrong section / field type (#4895) | `"Field '{field}' must be ..."` (e.g. non-mapping `agents`, `permissions`, `system_view`) |
| `orchestrator-workers` without `orchestrator` (#4895) | `"Permission preset 'orchestrator-workers' requires an agent keyed 'orchestrator' in 'agents'"` |
| Invalid permission preset | `"Invalid permission preset '{preset}': must be one of [full-mesh, orchestrator-workers, none]"` |
| Unknown agent in permissions | `"Unknown agent in permissions: {name}"` |
| Missing schedule fields | `"Agent '{agent}' schedule {i}: missing '{field}'"` |

### Runtime Errors (HTTP 500)

#### Partial Deployment Failure
```json
{
  "error": "Deployment failed",
  "failed_at": "my-system-worker2",
  "created": ["my-system-worker1"],
  "reason": "Template not found: github:invalid/repo"
}
```

**Behavior**:
- Agents created before failure remain in system
- User must manually clean up partial deployment
- Audit log records partial failure with created agents list

#### Generic Deployment Error
```json
{
  "detail": "Deployment failed (OperationalError — details in backend logs)"
}
```

The body names the exception class only; the full exception and traceback go to the backend log, scrubbed of URL userinfo and credential shapes first (#4284). The apply catch-all answers the same way: `Apply failed (<Class> — details in backend logs)`.

### Not Found Errors (HTTP 404)

| Endpoint | Condition | Detail Message |
|----------|-----------|----------------|
| `GET /api/systems/{name}` | No agents with prefix | `"System '{name}' not found or no accessible agents"` |
| `POST /api/systems/{name}/restart` | No agents with prefix | `"System '{name}' not found or no accessible agents"` |
| `GET /api/systems/{name}/manifest` | No agents with prefix | `"System '{name}' not found or no accessible agents"` |

### Authentication Errors (HTTP 401)

All endpoints require valid JWT token via `get_current_user` dependency.

**Missing or Invalid Token**:
```json
{
  "detail": "Not authenticated"
}
```

## Security Considerations

### Authentication & Authorization
- **JWT Required**: All endpoints use `get_current_user` dependency
- **Ownership**: Agents created are owned by authenticated user
- **Access Control**: Only accessible agents returned in list/get operations
- **Audit Trail**: All operations logged with user ID and IP address

### Input Validation
- **YAML Parsing**: Uses `yaml.safe_load` (prevents code execution)
- **Name Validation**: Regex validation for system and agent names
- **Template Validation**: Must start with `github:` or `local:`
- **Permission Validation**: All referenced agents must exist in manifest

### Partial Failure Handling
- **Atomic Per-Agent**: Each agent creation is atomic
- **Rollback**: No automatic rollback - partial deployments remain
- **Transparency**: Response includes list of successfully created agents
- **Audit Log**: Partial failures logged with error details

### Credential Security
- **No Exposure**: Credentials never included in manifests or exports
- **Agent Isolation**: Each agent has isolated credential storage (Redis)
- **MCP API Keys**: Generated per-agent for MCP tool access
- **Audit Logging**: Credential operations logged (values masked)

### YAML Export Security

**Bug Fixed (2025-12-18)**:
- **Issue**: Python object tags in exported YAML (security risk)
- **Root Cause**: ORM objects serialized instead of values
- **Fix**: Use `get_setting_value()` and convert Schedule objects to dicts
- **Impact**: Eliminated remote code execution vector

**Safe Export**:
```yaml
# GOOD (after fix)
prompt: System-wide instructions

# BAD (before fix)
prompt: !!python/object:db_models.Setting
  key: trinity_prompt
  value: System-wide instructions
```

## Testing

### Test Suite Organization

**Test File**: `tests/test_systems.py` (~870 lines, 9 test classes)

#### Test Categories
- **Smoke Tests** (`@pytest.mark.smoke`): YAML parsing and validation (no agent creation)
- **Core Tests**: Deployment, permissions, folders, schedules
- **Slow Tests** (`@pytest.mark.slow`): Full multi-agent system tests with all features
- **Integration Tests**: Complete workflows (export and redeploy)
- **Edge Cases**: Error handling, authentication, validation
- **Resilient Deploy** (`TestResilientDeploy`, trinity-enterprise#125): partial deploy
  continues + reports `failed[]`, total failure returns 500 + report body, strict
  aborts with the original status. Failure vector: `resources: {cpu: "3"}`
  (deterministic pre-side-effect 400). Hermetic router coverage lives in
  `tests/unit/test_ent125_resilient_system_deploy.py` (14 tests: survivor scoping,
  config-phase degradation, reason normalization/sanitization, prompt-write gating,
  orchestrator-failed warning).

### Phase 1 Tests: YAML Parsing and Validation

#### TestSystemManifestParsing (Line 130)

**test_dry_run_minimal_manifest**
- Action: POST with minimal valid manifest, dry_run=true
- Expected: 200, status="valid", agents_to_create populated
- Verifies: Basic YAML parsing and response structure

**test_dry_run_invalid_yaml**
- Action: POST with malformed YAML syntax
- Expected: 400, error contains "YAML parse error" or "parse"
- Verifies: YAML syntax validation

**test_dry_run_missing_name**
- Action: POST without "name" field
- Expected: 400, error contains "name"
- Verifies: Required field validation

**test_dry_run_missing_agents**
- Action: POST without "agents" field
- Expected: 400, error contains "agents"
- Verifies: Required field validation

**test_dry_run_invalid_system_name**
- Action: POST with uppercase system name
- Expected: 400
- Verifies: System name format validation

**test_dry_run_invalid_template_prefix**
- Action: POST with template not starting with github: or local:
- Expected: 400, error mentions "github:" or "local:"
- Verifies: Template format validation

**test_dry_run_invalid_permission_preset**
- Action: POST with unknown permission preset
- Expected: 400, error contains "preset"
- Verifies: Permission preset validation

**test_dry_run_both_preset_and_explicit**
- Action: POST with both preset and explicit permissions
- Expected: 400
- Verifies: Mutually exclusive permission config validation

### Phase 2 Tests: System Deployment

#### TestSystemDeployment (Line 262)

**test_deploy_minimal_system**
- Action: Deploy minimal system with one agent
- Expected: 200, status="deployed", agent created with correct name
- Verifies: Basic deployment flow
- Cleanup: Delete created agent

**test_deploy_conflict_resolution**
- Action: Deploy same manifest twice
- Expected: Second deployment creates agent with _2 suffix, warnings present
- Verifies: Conflict resolution with incremental suffix
- Cleanup: Delete both agents

**test_deploy_updates_trinity_prompt**
- Action: Deploy with prompt field
- Expected: 200, prompt_updated=true, GET /api/settings/trinity_prompt returns updated value
- Verifies: Trinity prompt database update
- Cleanup: Delete created agent
- Non-admin callers: `tests/unit/test_4025_deploy_prompt_admin_only.py` (creator JWT and an
  agent key with `agents.manage` deploy the fleet but not the prompt; parity with
  `PUT /api/settings/trinity_prompt` across seven principals, two of which (a connector
  key and a portal-delegate key) the deploy route's fence already refuses; the predicate
  itself is pinned against `assert_admin` across every MCP scope)

### Phase 3 Tests: Permissions

#### TestSystemPermissions (Line 368)

**test_full_mesh_permissions**
- Action: Deploy 3 agents with preset: full-mesh
- Expected: Each agent has permissions to call 2 other agents
- Verifies: Full-mesh permission pattern
- Cleanup: Delete 3 agents

**test_orchestrator_workers_permissions**
- Action: Deploy with preset: orchestrator-workers
- Expected: Orchestrator has 2 permissions, workers have 0
- Verifies: Orchestrator-workers permission pattern
- Cleanup: Delete 3 agents

**test_explicit_permissions**
- Action: Deploy with explicit permission matrix
- Expected: Manager can call analyst, analyst has no permissions
- Verifies: Explicit permission configuration
- Cleanup: Delete 2 agents

**test_none_permissions_preset**
- Action: Deploy with preset: none
- Expected: All agents have 0 permissions
- Verifies: Permission clearing
- Cleanup: Delete 2 agents

### Phase 4 Tests: Folders and Schedules

#### TestSystemFolders (Line 553)

**test_shared_folders_configuration**
- Action: Deploy with folders config (expose/consume settings)
- Expected: GET /api/agents/{name}/folders returns correct expose/consume values
- Verifies: Shared folder configuration
- Timeout: 120s (folder configuration is slow)
- Cleanup: Delete 2 agents

#### TestSystemSchedules (Line 605)

**test_schedules_created**
- Action: Deploy with 2 schedules
- Expected: schedules_created >= 2, GET /api/agents/{name}/schedules returns schedules
- Verifies: Schedule creation and database storage
- Cleanup: Delete agent

### Phase 5 Tests: Auto-Start

#### TestSystemAutoStart (Line 656)

**test_agents_started_after_deployment**
- Action: Deploy 2 agents
- Expected: Both agents have status "running" or "starting" after 10s
- Verifies: Auto-start after deployment
- Cleanup: Delete 2 agents

### Phase 6 Tests: Backend Endpoints

#### TestSystemBackendEndpoints (Line 702)

**test_list_systems_endpoint**
- Action: Deploy system with 2 agents, call GET /api/systems
- Expected: System appears in list with agent_count=2, 2 agents in array
- Verifies: System grouping and listing
- Cleanup: Delete 2 agents

**test_get_system_endpoint**
- Action: Deploy system, call GET /api/systems/{name}
- Expected: Detailed system info with agent list
- Verifies: System detail retrieval
- Cleanup: Delete agent

**test_get_nonexistent_system_returns_404**
- Action: GET /api/systems/nonexistent-system-12345
- Expected: 404
- Verifies: Not found error handling

**test_restart_system_endpoint**
- Action: Deploy system, call POST /api/systems/{name}/restart
- Expected: Agent name in "restarted" array
- Verifies: System restart functionality
- Cleanup: Delete agent

**test_export_manifest_endpoint**
- Action: Deploy system, call GET /api/systems/{name}/manifest
- Expected: Valid YAML with system name and agents
- Verifies: YAML export functionality
- Cleanup: Delete agent

### Phase 7 Tests: Complete Workflows

#### TestSystemCompleteWorkflows (Line 862)

**test_complete_system_deployment** (@pytest.mark.slow)
- Action: Deploy full system with prompt, folders, schedules, permissions
- Expected: All configurations applied, agents running, trinity_prompt updated
- Verifies: End-to-end deployment with all features
- Timeout: 120s (complex multi-agent deployment)
- Cleanup: Delete 2 agents

**test_export_and_redeploy** (@pytest.mark.slow)
- Action: Deploy system, export manifest, redeploy from export
- Expected: Second deployment creates with _2 suffix
- Verifies: Export-import round trip
- Cleanup: Delete 2 agents

### Phase 8 Tests: Edge Cases

#### TestSystemEdgeCases (Line 1009)

**test_deploy_requires_authentication**
- Action: POST /api/systems/deploy without auth
- Expected: 401
- Verifies: Authentication requirement

**test_deploy_empty_manifest**
- Action: POST with empty manifest string
- Expected: 400
- Verifies: Empty manifest validation

**test_deploy_with_unknown_agent_in_permissions**
- Action: POST with nonexistent agent in explicit permissions
- Expected: 400
- Verifies: Permission reference validation

**test_list_systems_requires_auth**
- Action: GET /api/systems without auth
- Expected: 401
- Verifies: Authentication requirement

**test_restart_nonexistent_system**
- Action: POST /api/systems/nonexistent-12345/restart
- Expected: 404
- Verifies: Not found error handling

### Test Status

**Note**: Test suite line numbers are approximate as tests are frequently updated. Run `pytest tests/test_systems.py -v --collect-only` to see current test list.

**Test Coverage**:
- ✅ YAML parsing and validation
- ✅ Dry run mode
- ✅ Agent creation with naming convention
- ✅ Conflict resolution
- ✅ Trinity prompt updates
- ✅ All permission presets (full-mesh, orchestrator-workers, none, explicit)
- ✅ Shared folder configuration
- ✅ Schedule creation
- ✅ Agent auto-start
- ✅ Backend endpoints (list, get, restart, export)
- ✅ Complete workflow (export and redeploy)
- ✅ Error handling and edge cases
- ✅ Authentication requirements

### Running Tests

**All System Tests**:
```bash
pytest tests/test_systems.py -v
```

**Smoke Tests Only** (fast, no agent creation):
```bash
pytest tests/test_systems.py -m smoke -v
```

**Skip Slow Tests**:
```bash
pytest tests/test_systems.py -m "not slow" -v
```

**Single Test**:
```bash
pytest tests/test_systems.py::TestSystemManifestParsing::test_dry_run_minimal_manifest -v
```

**With Coverage**:
```bash
pytest tests/test_systems.py --cov=src/backend/routers/systems --cov=src/backend/services/system_service --cov-report=html
```

## Related Flows

### Upstream Flows (Dependencies)
- **[Agent Lifecycle](agent-lifecycle.md)** - Agent creation via `create_agent_internal()`
- **[Template Processing](template-processing.md)** - GitHub and local template loading
- **[Credential Management](credential-management.md)** - Credential resolution for agents

### Downstream Flows (Triggered by System Deployment)
- **[Trinity Prompt Injection](system-wide-trinity-prompt.md)** - Global prompt injection into agents
- **[Agent Permissions](agent-permissions.md)** - Permission configuration (Phase 2)
- **[Agent Shared Folders](agent-shared-folders.md)** - Shared folder setup (Phase 2)
- **[Scheduling](scheduling.md)** - Cron-based automation (Phase 2)
- **[Agent Start](agent-start.md)** - Auto-start with Trinity injection
- **[Agent Tags & System Views](agent-tags.md)** - Automatic tagging and System View creation (ORG-001 Phase 4)

### Related Features
- **[MCP Orchestration](mcp-orchestration.md)** - MCP tools for system management
- **[Activity Monitoring](activity-monitoring.md)** - Track system deployment activities
- **[Audit Logging](audit-logging.md)** - Comprehensive audit trail

## Implementation History

### Phase 1: Basic Deployment (2025-12-17)
- YAML parsing with Pydantic validation
- `POST /api/systems/deploy` endpoint
- Dry run mode for validation preview
- Agent creation with `{system}-{agent}` naming
- Conflict resolution with `_N` suffix
- Global `trinity_prompt` update from manifest
- Audit logging (success and partial failure)
- WebSocket broadcasts for agent creation
- Reuses `create_agent_internal()` for consistent agent creation

### Phase 2: Permissions, Folders, Schedules (2025-12-18)
- Permission presets: `full-mesh`, `orchestrator-workers`, `none`
- Explicit permission matrix support
- Shared folder configuration per agent
- Schedule creation per agent
- Auto-start all agents after configuration
- Trinity injection on agent start

### Phase 3: MCP Tools and Backend APIs (2025-12-18)
- MCP tools: `deploy_system`, `list_systems`, `restart_system`, `get_system_manifest`
- Backend endpoints: `GET /systems`, `GET /systems/{name}`, `POST /systems/{name}/restart`, `GET /systems/{name}/manifest`
- Export manifest function to generate YAML from deployed systems
- System grouping by prefix (hyphenated name support)
- MCP API key authentication support

### Bug Fixes (2025-12-18)
- **P0**: YAML export serialization (eliminated Python object tags)
- **P1**: List systems prefix extraction (handle hyphenated names)
- **P2**: Test configuration (default password, timeouts)
- **Import Errors**: Fixed missing `list_agents_for_user` references
- **Template Endpoints**: Fixed 500 errors in template retrieval

### ORG-001 Phase 4: Tags and System Views (2026-02-17)
- **Automatic Tagging**: System name auto-applied as tag to all agents
- **Default Tags**: `default_tags` in manifest applied to all agents
- **Per-Agent Tags**: `tags` field in agent config for specific agents
- **System View Creation**: `system_view` in manifest auto-creates Dashboard sidebar view
- **Migration Script**: `scripts/management/migrate_prefixes_to_tags.py` for existing agents

### Future Phases
- **Phase 5 (Planned)**: Frontend UI
  - Manifest editor with syntax highlighting
  - System list and detail views
  - Deployment history and rollback
  - Visual permission matrix editor

## Key Files Reference

| File | Lines | Purpose |
|------|-------|---------|
| `src/backend/models.py` | 221-273 | Pydantic models for manifests and requests (ORG-001 Phase 4: SystemViewConfig, tags fields) |
| `src/backend/services/system_service.py` | 1-560 | YAML parsing, validation, deployment logic, configure_tags(), create_system_view() |
| `src/backend/routers/systems.py` | 1-230 | FastAPI endpoints for system management |
| `src/backend/database.py` | 524-528 | Settings table definition |
| `src/backend/db/tags.py` | 1-222 | TagOperations for agent tagging (ORG-001 Phase 1) |
| `src/backend/db/system_views.py` | 1-259 | SystemViewOperations (ORG-001 Phase 2) |
| `src/mcp-server/src/tools/systems.ts` | 1-205 | MCP tools for system operations |
| `scripts/management/migrate_prefixes_to_tags.py` | 1-100 | Migration script for existing agent prefixes |
| `tests/test_systems.py` | 1-870 | Comprehensive test suite (9 test classes) |

---

## First-Run Default Seed (trinity-enterprise#124)

On a genuinely fresh install, Trinity auto-deploys a bundled default manifest
once, right after first-time setup — the multi-agent generalization of the
Cornelius seeder (ent#107).

**Service**: `src/backend/services/system_seed_service.py`

**Flow**: `routers/setup.py` (setup-completion background task) and `main.py`
lifespan (safety-net, gated on `setup_completed`, strong task ref) both call
`ensure_first_run_seeded()`, which:

1. **Resolves the persisted first-run verdict** (`first_run_fresh`
   system-setting): stored value wins; else computed ONCE as
   `count_non_system_agents() == 0`, with `cornelius_seeded == "true"` forcing
   NOT-fresh (an established ent#107-era install — even one whose agents were
   all deleted — never wakes up to a surprise fleet). Persisting the verdict
   is load-bearing: recomputing per pass is poisoned by the first seeder's own
   agents (a failed fleet deploy could never retry; a failed Cornelius would
   self-mark seeded after the fleet lands). DB error ⇒ verdict `None`
   (undetermined, nothing persisted, everything defers).
2. Runs `cornelius_agent_service.ensure_seeded(fresh=verdict)` (unchanged
   behavior; `fresh=None` falls back to its legacy internal count).
3. Runs `system_seed_service.ensure_seeded(fresh=verdict)`:
   - Skips (no flag burn): Docker unavailable, disable sentinel, verdict
     undetermined, admin missing (pre-setup), manifest unavailable, lock held.
     The `system_seed:provision` lock is taken + released through the shared
     `redis_breaker_util.SingleFlightLock` (#1920): a unique per-acquire token
     + compare-and-delete release (kept LOCAL to the pass, never on the module
     singleton), so a slow pass whose TTL lapsed can no longer delete a
     *successor's* live lock — the pre-#1920 tokenless `delete`. This is class
     hygiene, NOT the double-seed guard (the existence backstop below is that).
   - Converges the flag without deploying: verdict not-fresh, or **existence
     backstop** — any final `{system}-{short}` name already reserved
     (`is_agent_name_reserved`, soft-deleted included). The backstop is the
     real duplicate guard: the deploy path suffixes name collisions (`_N`)
     instead of 409ing, so a fail-open SETNX race would otherwise double-seed.
   - Deploys via `system_service.deploy_manifest(strict=False)` as the admin
     owner, `request=None`.
   - Flag policy: `deployed`/`partial` → `default_system_seeded=true`
     (+ `default_system_seed_info` JSON: manifest name/sha256/source/status/
     counts/timestamp; a partial fleet is never re-deployed — that would
     suffix-duplicate survivors); `failed` (0 created) / exception → flag NOT
     set, later pass retries safely.
   - Honest status: partial / failed / seed-path error (e.g. parse-broken
     override) / unreadable-override / crash-interrupted partial fleet (the
     converge backstop finding only SOME names reserved) each raise ONE
     operator-queue alert (`platform_alerts.observe` on `trinity-system`,
     subject `system_seed:<kind>`, ended by the platform when a later seed
     succeeds; the id carries the #1632 reserved prefix `system-seed-`, so an
     agent cannot pre-create-and-silence it; best-effort).

**Manifest resolution**: `TRINITY_DEFAULT_SYSTEM_MANIFEST` env, read at call
time and `strip()`ed (compose `${VAR:-}` arrives set-but-empty ⇒ bundled):
a path ⇒ operator override (unreadable ⇒ loud failure, NO bundled fallback);
`disabled`/`none`/`off`/`0`/`false` ⇒ seeding disabled (flag not burned, so
re-enabling on a still-fresh install seeds); unset ⇒ bundled
`config/manifests/default-system.yaml` — baked into the backend image
(Dockerfile COPY) **and** bind-mounted via `./config/manifests` in both
compose files (the dev compose `./src/backend:/app` mount shadows image
COPYs, so the mount is load-bearing locally). The e2e CI stack sets the
`disabled` sentinel explicitly to keep its zero-agent baseline.

**Bundled fleet**: the in-tree acme trio (`local:scout`/`sage`/`scribe`)
deployed as the coherent team its CLAUDE.md content assumes (`name: acme`,
shared folders, `preset: full-mesh`); no `schedules:` (zero-credential
installs must not accumulate failing crons), no `prompt:` (never mutates the
platform-wide `trinity_prompt`). Content is data — ent#137's curated public
fleet replaces the manifest without touching the mechanism.

**Other bundled manifests are inert** — `system_seed_service.BUNDLED_MANIFEST_PATH`
is hard-coded to `default-system.yaml` and nothing globs the directory, so
adding a manifest to `config/manifests/` ships **data, not a trigger**. #1931
added `vc-due-diligence.yaml` (the eleven `hidden: true` `dd-*` demo templates,
~40 GB of declared memory limits) on exactly that basis: it can only be
incurred by a deliberate authenticated `POST /api/systems/deploy`.

**Tests**: `tests/unit/test_ent124_default_system_seed.py` (includes
executor's-own-parser validation of the real bundled manifest + in-tree
template existence — learnings 2026-07-23 blank-agent trap). #1931 widened the
two on-disk checks (`local:` → `template.yaml` + `CLAUDE.md`; declared
`commands:` → `.claude/commands/<n>.md`) from `default-system.yaml` to a
**glob** over `config/manifests/*.yaml`, parametrised so a failure names the
manifest — they are properties of any bundled manifest, and this is what
auto-enrols the next one. `tests/unit/test_1931_manifest_roster.py` adds
`validate_manifest` over the same glob plus the roster check: a template's
CLAUDE.md may name its collaborators literally (`acme-scout`,
`research-network-researcher`, `vc-due-diligence-dd-founder`), and since
deployed names are `f"{manifest.name}-{short}"`, a renamed system or short name
deploys a healthy fleet that cannot talk to itself.

## Teardown — the public half (ent#454)

Deploy's inverse. **The verb itself is an entitlement-gated module and its design
lives in the private tree** (`trinity-enterprise/docs/memory/feature-flows/`, per the
#151 doc-follows-the-code rule). What follows is what lives in *this* repo.

### The membership primitive gained two facts, and did not fork (#2373 → ent#454)

`system_member_names` keeps its signature and becomes a **thin wrapper**; the body
moved verbatim into `system_membership`, which also returns:

| Field | Why a DESTRUCTIVE consumer needs it |
|---|---|
| `tags_readable` | The body deliberately degrades to the **raw name prefix** when the tag read fails, and #2373 argues that ranking for `restart`: over-capture restarts one extra container and logs it, under-capture restarts a SUBSET and reports success. A verb that **deletes** inverts the cheap half — over-capture removes an innocent agent's container — so such a consumer can **refuse** instead of degrading, at its own call site, without a fourth membership rule. `get_system` / `restart_system` / `export_manifest` keep the degrade behaviour they were designed around. |
| `evidence` (`tag` \| `prefix` \| `both`) | *Why* each name is a member. The prefix fallback's documented residual (`acme` may capture `acme-extra-worker`) is invisible in a flat name list; per-member evidence lets a caller show "matched by name only, not tagged by a deploy" and let the operator opt that member out. |

`evidence` is derived from the same two sets that decided membership (`tagged`,
`narrowed`), so it cannot disagree with them.

Pinned as **properties**, not cases (`tests/unit/test_ent454_teardown_membership.py`),
because #2373's fallback rule was wrong three times and each wrong rule passed the case
test written for its predecessor: `members ⊇ raw prefix match` whenever the tags are
unreadable, `tagged ⊆ members` whenever they are readable, wrapper equivalence over
generated rosters, and evidence keyed by exactly the members. The named incidents (the
eleven `vc-due-diligence-dd-*`, an agent named exactly `acme`, the sibling-prefixed
`acme-api-worker`) stay as discrete cases — the fixture, not the ceiling.

One honest asymmetry, found by Hypothesis and kept: an empty roster or empty system name
is answered from the inputs and never reaches the tag read, so it reports
`tags_readable: True`. A destructive caller refuses on `False`, and refusing a teardown
of a system with no members would be a 503 where 404 is the truth.

### Naming-aware membership and the bare edge cases (#4131)

`system_membership(system, roster, naming=None)` takes the manifest's naming. Apply (`read_apply_snapshot`, the only caller that passes it, pinned by an AST test) passes `manifest.naming`: under `bare` membership is the tag only — the tag read still runs, so an outage still reports `tags_readable=False` and apply refuses. With `naming=None` (`get_system`, `restart_system`, `get_system_manifest`, teardown: nothing stores the naming) bare is inferred the way `export_manifest` infers it — tags readable and every tagged member unprefixed — and the prefix step is dropped; a prefixed system (any tagged member carries `<system>-`), a system with no tagged member and the unreadable-tag path keep the #2373 union and the raw-prefix fallback untouched. So apply, list, get, restart and export agree that an untagged `<system>-x` beside a bare system is not a member. Accepted residual: a prefixed system whose every tagged member was renamed off the prefix while another member lost its tag is read as bare, and restart under-restarts that one member. The other direction is a residual too: a bare system with any tagged member whose name starts with `<system>-` (an adopted prefix-shaped name, say) is read as prefixed by restart, get, export and teardown, so an untagged `<system>-x` lookalike is reached by name while apply under `naming: bare` says it is not a member; the adoption warning says so.

Under `naming: bare` a declared untagged name is adopted whatever its shape; an undeclared untagged `<system>-x` is neither member, drift nor blocker. When an adopted name starts with `<system>-`, the adoption warning names the explicit `?naming=bare` export, because a default export then infers `prefixed`.

Manifest keys accept the create route's charset (`MANIFEST_KEY_RE`, `[a-z0-9_.-]`, no leading `_`/`.`/`-`, no trailing `-`) in both modes, so a member the platform suffixed (`writer_2`, chained `writer_2_2`) exports under a key that parses again; the drift note recognises chained suffixes.

`deploy: false` governs apply only. `read_apply_snapshot` sets `ApplyMemberState.tagged_by_system` when a declared-only name is a roster member by tag, and `_plan_declared_only` adds the report `declared_only_member_tagged` (`_DECLARED_ONLY_TAGGED_NOTE`: restart restarts it, teardown removes it, remove the tag by hand to keep it out). In a prefixed system an untagged declared-only name that is a member by the prefix alone sets `prefixed_by_system` instead, and the report is `declared_only_member_prefixed` (`_DECLARED_ONLY_PREFIXED_NOTE`: restart and teardown reach it by name, rename it to keep it out). Both are reports; nothing is written. Declared-only names are excluded from the prefix-only evidence gate in both modes.

### The auto-view description is one constant

Nothing persists a system↔view link: `create_system_view` marks the view it creates only
by its description plus the system tag in `filter_tags`. That literal is now
`system_service.SYSTEM_VIEW_AUTO_DESCRIPTION`, shared by the writer and by any reader
that has to find the view again — one vocabulary for one fact.

### MCP: a license-blind proxy (Invariant #13)

`teardown_system` in `src/mcp-server/src/tools/systems.ts` knows nothing about
entitlement. It proxies the gated route and reports what the route says, keeping three
operator situations distinct — 404 (the module is absent on this build), 403 (not
licensed, or an agent-scoped key on a human-only verb) and 503 (membership unverified,
flagged retryable) — because flattening them is how a human on a user key gets told a
licensed feature "doesn't exist". It never throws: a thrown error reaches an agent as an
opaque transport failure it cannot reason about. A `failed` report arriving as HTTP 500 is
returned as a **result**, since its per-member reasons are the only actionable output.

It reads `ApiError.body` rather than regexing `ApiError.message` — the field is retained
verbatim for exactly this purpose (ent#443), and its own docstring says the regex is what
breaks when the message format changes.

`dry_run` defaults to **`true`** here, the opposite of `deploy_system`: an unwanted
preview costs a round trip, an unwanted execute costs a fleet.

### UI: the gated half of the Systems section

`components/systems/SystemTeardownPanel.vue` + `TeardownPreview.vue` +
`TeardownResult.vue` over the teardown half of `stores/systems.js`, rendered only when
`enterprise_features` carries `system_teardown` (so an OSS build's Systems section is
unchanged), on top of the section's existing `creator` gate.

The preview is a **checklist**, which is the design and not decoration: a member whose
`evidence` is `prefix` may belong to a sibling system, the server cannot tell, and the
badge plus the per-member box is the mechanism. The confirmed list is sent back on execute
and intersected with freshly re-resolved membership.

Which boxes arrive **ticked** is the load-bearing half, and it is decided in the store
(`teardownDefaultSelection`) rather than the panel's watcher — `vitest.config.js` pins
`environment: 'node'`, so a default written into a `.vue` watcher is a rule no runnable
test can execute, and it shipped wrong for exactly that reason. A confirmed member
(`tag`/`both`) is ticked and is an **opt-out**; a `prefix` member is **unticked** and is
an **opt-in**, with the short selection explained above the list so it does not read as a
miscount. The 503 refusal does not already cover this: a `prefix` member also appears in
the **healthy** state — tags read fine, that one agent simply has no tag row — where
`membership_verified` is true and Remove is ENABLED. #2373's ranking (under-capture is
cheaper than over-capture) is right for `restart` and inverts for a verb that deletes,
which is the same argument that makes teardown refuse rather than degrade.

The refusal banner names **no** specific fault. `membership_verified` is one boolean over
two independent faults (`tags_readable AND roster_complete`) and cannot say which fired,
so the banner states the consequence — identical either way — and quotes the server's own
warning for the cause. Naming the tag read there was a false statement on the roster arm,
where the tags are perfectly readable and it is the agent LIST that is incomplete. Warning
routing partitions: the banner claims the membership pair while it is rendering, the
protected-agents and ephemeral lines are suppressed because they have dedicated blocks,
and Notes takes the remainder by subtracting what the banner took — never by a second
independent regex, which is two chances to drop a line silently.

The "Also removed" tag line carries **no count**. `SystemTeardownTag.member_count` is
`len(members)` — every candidate, tagged or matched by name — so rendering it as
"(N tagged)" overstates the tag whenever any member is `prefix`, and in the refusal state
it quoted a figure from the very read the banner above says failed. The total the operator
needs is already stated on the list itself.

Remove is gated on **four** conditions, each blocking something the others do not: the
preview is current for the typed name, membership was verified, the consequence is
acknowledged (ent#126's `:acknowledged` / `update:acknowledged` contract, reused
rather than re-invented, under its own `data-testid="teardown-ack-checkbox"` —
both panels render on one page, so sharing the ADDRESS would make every
`getByTestId('ack-checkbox')` strict-mode ambiguous), and at least one agent is
checked. A disabled button states which one is missing.

Tone switches on `status`, never the HTTP code (the ent#126 rule: `partial` is 200,
`failed` is 500 with the report as the body). `skipped` / `failed` / `aborted` render as
three different things with per-reason operator copy — a refusal is not a breakage, and an
un-attempted member is neither. A `discarded` ghost never claims recoverability. A timeout
reports "outcome unknown" and offers **no** retry, because cancelling the request does not
cancel the serial server-side removal.

System names are **typed**, or handed over from a deploy result (`DeployResult.vue` gains a
de-emphasised, entitlement-gated "Remove this system"). Never `GET /api/systems`, which
groups by the last hyphen rather than by the predicate and so reports names that are not
systems.

`ManifestPreview.vue`'s *"There is no un-deploy"* warning now tracks the **capability**:
still exactly true where the module is absent. Retiring it everywhere because one edition
gained the verb would have been the dishonest fix.

### What a REMOVAL needs from the roster that a read does not (review, 2026-09-13)

Every OSS sibling on this surface resolves its roster with `get_accessible_agents`,
which iterates `list_all_agents_fast()` — **containers**. An agent's identity, though,
is its `agent_ownership` row (#1747), and the gap between the two is routine rather than
exotic: the #834 Phase 1c recovery flow leaves a live row with no container *by design*,
as does a `docker prune`, a daemon reset, or a crash between the row write and container
creation. `DELETE /api/agents/{name}` was fixed to delete such an agent; a fleet verb
reading the same roster could not even see it.

For `get_system` / `restart_system` / `export_manifest` that is cosmetic. For a verb that
reports **completion** it is the §3 under-capture failure one layer below where teardown
already guards it: remove the ten members you can see, answer `torn_down`, and the
eleventh keeps its live row and its reserved name — so the re-deploy produces exactly the
`_N`-suffixed duplicate the feature exists to undo. So teardown supplements its roster
from the ownership rows, filtered by the same access rule `get_accessible_agents` applies,
and shows such a member as `status: "no container"`.

That supplement is only safe because of the #2196 **tri-state** reader:
`agent_container_states()` answers `None` for *Docker could not be asked* and `{}` for
*asked, no containers*. Treating those alike would make a denied socket report the whole
fleet as container-less and soft-delete every row while its container kept running — a
worse bug than the one being fixed. An unreadable Docker therefore supplements nothing and
**refuses on both paths** (503), rather than the 404 an empty roster used to produce:
"System not found" is a false statement about a fleet nobody could ask.

### Tests

| File | Covers |
|---|---|
| `tests/unit/test_ent454_teardown_membership.py` | The membership properties + the named collision incidents + the one-constant auto-view description (asserted *through* `create_system_view`, never by restating the literal) |
| `tests/unit/test_ent454_teardown_frontend.py` | Source-anchored template facts a node-environment vitest cannot see: the four Remove gates, the `prefix` badge, the entitlement gate wrapping the whole panel, one definition of the feature id, tone-on-`status`, the capability-aware install warning, and the four rendered-UI defects found by click-through (the panel defers to the store's default selection, the short selection is explained, the refusal names no fault the flag cannot identify, the tag line claims no count). Copy assertions go through `_prose`, which strips comments *and* collapses wrapping — one of them matched its own JSDoc line on the first run, and another broke on a re-wrap that changed no words |
| `src/frontend/tests/unit/systemsTeardown.spec.js` | The store: the gated URL and verb, `agents` under axios's `data` (the only place axios reads a DELETE body — passing it positionally sends nothing and the server then removes *every* member), the preview↔name binding, the `failed`-at-500 result, timeout-as-unknown-outcome, and the arriving **default selection** — that `prefix` is excluded in the HEALTHY state too, that `tag`-only evidence still counts as confirmation, and that a wholly-untagged system selects nothing |
| `src/mcp-server/src/tools/systems.teardown.test.ts` | The tool: preview-first default, verb/path/body, and the three distinct degradations |

## Post-deploy endpoints (#2373)

The four post-deploy endpoints were essentially untouched since 2025 while every
commit since ent#124 hardened the *deploy* half. What changed:

**Membership is one predicate — `system_service.system_member_names`.**
`get_system`, `restart_system` and `export_manifest` each matched
`startswith(f"{system_name}-")`, so an operation on `acme` also captured every
agent of a system named `acme-extra` — including `restart`, which stops and
starts containers. Tags come first, because `configure_tags` already applies the
system name to every member: a tag is a **record** of membership where a prefix
is an inference from a naming convention. The prefix survives only as a fallback
for pre-tag deployments, and it is narrowed — an agent carrying some other tag
`T` whose own prefix claims it (`name.startswith(f"{T}-")`) is excluded, so a
tagged `acme-extra` agent is never captured by `acme` even on that path. A tag
read that fails degrades to the RAW PREFIX rather than 500ing, and deliberately
narrows no further. Two narrower rules were tried there and both lost members of
a healthy system: excluding any member whose short name contains a hyphen dropped
all eleven `vc-due-diligence-dd-*` agents of the bundled flagship manifest, and
excluding on roster evidence dropped `acme-api-worker` — an ordinary member whose
manifest key is `api-worker` sitting beside key `api` — and returned an EMPTY set
whenever an agent happened to be named after the system itself, since that name
prefixes every member. The distinction does not exist in the names:
`acme-extra-worker` is `worker` of `acme-extra` or `extra-worker` of `acme`, and
only a tag can say which. Both errors are real and they are not symmetric —
`restart_system` shares this predicate, so over-capture restarts one agent too
many and logs it, while under-capture restarts a SUBSET and reports success. The
fallback is pinned as a superset of the raw prefix so a third narrowing rule
cannot be invented here. Residual, stated rather than hidden: while the tags are
unreadable, `acme` may capture `acme-extra-worker` — the pre-#2373 behaviour, on
an error path, ending when the read recovers. Two systems deployed BEFORE tagging
where one name is a prefix of the other stay ambiguous for the same reason.
This predicate
is also the prerequisite for the teardown verb, where the same collision would
delete rather than restart.

**`GET /{name}` returns real schedules.** It called `db.get_agent_schedules`,
which does not exist — the facade exposes `list_agent_schedules`, and
`database.py` deliberately has no `__getattr__` fallback. The `AttributeError`
was swallowed by the surrounding `except Exception`, so every response omitted
`schedules` for every agent and logged one warning each, while the suite never
asserted on the key. Exactly the failure mode the db facade's own comment warns
about.

**`POST /{name}/restart` is `require_role("creator")` AND human-only.** It was
bare `get_current_user` — below `POST /deploy` and below even the read-only
bundled-catalog routes — so any authenticated principal could stop and start
every container in a system whose agents it could see.

The second half is a separate gate, and an earlier draft of this paragraph got
it backwards: **`require_role` does NOT reject agent principals.** It rejects
CONNECTOR principals only, and its own docstring says so deliberately —
`require_role("creator")` on `POST /api/agents` is what makes ent#69 Part 2
agent-spawned creation work, so a blanket rejection there would break ghost
spawning. Do not "fix" `require_role`; the guard belongs at the endpoint, which
now calls `reject_agent_principal` explicitly.

That rejection is not merely a wider gate — it closes a **bypass**. The
per-agent equivalents (`POST /agents/{name}/start`, `/stop`, `/delete`) each
call `enforce_agent_spawn_scope`, so an agent-scoped caller may only start or
stop agents it actually SPAWNED (name *and* key id). `restart_system` loops
every member calling `container_stop` + `start_agent_internal` with **no**
per-member check, so reaching it with an agent key performs, in bulk and
unscoped, exactly the operation that is spawn-scoped one at a time — and on a
default admin-owned install an agent key resolves to its owner carrying the
owner's role, so the role gate alone admits the whole fleet
(trinity-ops-agent#232 class). Scoping per member was considered and rejected:
a system whose every member the caller spawned is a near-empty set, so it would
be a strange capability rather than a useful one.

**Export round-trips.** The non-full-mesh permissions branch sliced
`target_agent[len(system_name)+1:]` with no membership filter, so an edge
pointing outside the system exported as a garbage short name that then failed
`validate_manifest`'s unknown-agent check on re-deploy — the export broke its
own round trip. Both branches now test membership. And the export no longer
embeds the instance-global `trinity_prompt` as the manifest's `prompt:`:
deploying that elsewhere overwrote *that* instance's platform-wide prompt, and
since nothing records whether the source system ever set one, the only honest
export of an unknown is to omit it.

**Preview hardenings.** Unknown PER-AGENT keys now warn like top-level ones
(ent#126) — `credentials:`, `skills:`, `display_label:` are the fields users try
first and they vanished in silence. And preview and deploy resolve the identical
resource default through `_manifest_default_resources()` → the create path's
`_get_default_resource`; deploy hardcoded `{"cpu": "2", "memory": "4g"}` while
the preflight validated against the admin-configurable value, so they disagreed
the moment an admin moved the fleet default.

## Revision History

| Date | Changes |
|------|---------|
| 2026-12-04 | **#4895**: `parse_manifest` validates top-level and per-agent section types (wrong shapes such as `agents: [1, 2]` or non-mapping `permissions`/`system_view` return HTTP 400 naming the field and expected shape instead of HTTP 500 `AttributeError` or silent drop). `validate_manifest` refuses `permissions.preset: orchestrator-workers` with HTTP 400 when no `orchestrator` agent is declared (previously a warning beside `status: "valid"`). `resolve_schedule_previews` (dry run and `_assess_manifest`) validates cron expressions and timezones with `validate_cron_expression` so impossible crons or unknown timezones report `status: "invalid"` naming the offending schedule. |
| 2026-09-18 | **trinity-enterprise#454** (rendered-UI round): four defects that only a click-through could see, none of which any CI layer renders. The teardown preview **pre-ticked every member regardless of `evidence`** — an opt-OUT on a delete, in the healthy state the 503 refusal does not cover; the default moved to the store (`teardownDefaultSelection`, `prefix` excluded) where a node-environment vitest can execute it, and the per-member copy flipped to an opt-IN. The refusal banner named the **tag read** for a flag that covers two faults, false whenever the *ownership* read was the one that failed; it now states the shared consequence and quotes the server for the cause, with warning routing partitioned so no line is dropped or doubled. The "Also removed" tag line quoted **`(N tagged)`** from `member_count`, which is `len(members)` — wrong whenever any member is `prefix`, and quoted from the failed read itself in the refusal state; dropped. And the refusal advised *"try the preview again in a moment"* for a schema/permission fault that never clears. |
| 2026-09-13 | **trinity-enterprise#454**: deploy gained its inverse. The verb is an entitlement-gated module (private tree); this repo gained the edition-agnostic half — `system_membership` / `SystemMembership` beside `system_member_names` (now a thin wrapper over the same body, so #2373's ONE predicate stays one and a destructive consumer can rank a tag-read failure as a *refusal* at its own call site instead of forking it), the `SYSTEM_VIEW_AUTO_DESCRIPTION` constant shared by the auto-view's writer and any reader that has to find it again, the license-blind `teardown_system` MCP tool, and the gated "Remove a deployed system" panel. `ManifestPreview`'s "there is no un-deploy" warning now tracks the capability rather than being retired on every edition. Membership is pinned as Hypothesis **properties** — #2373's fallback was wrong three times and each wrong rule passed the case test written for its predecessor. |
| 2026-07-31 | **trinity-enterprise#126**: UI install surface (a stacked `#systems` section on the Library page — rebased onto ent#263, which renamed Templates -> Library and chose stacked sections over the `?tab=` strip this originally shipped; `components/systems/*` over the new `stores/systems.js`) + the read-only bundled-manifest catalog `GET /manifests` / `/manifests/{id}`. Dry-run gains `permission_edges` / `schedules_preview` / `system_view_requested` from **pure resolvers shared with the writers** (`configure_permissions` / `create_schedules` now loop over them), pinned by characterization tests captured green before the refactor. `_preflight_template` now validates **merged** resources through the create path's own `normalize_cpu` / `normalize_memory` — a shipped bundled manifest carried `cpu: 1.0`, previewed `valid`, and failed 100% of its agents (that manifest, a broken duplicate of the live seed, is deleted). `status` becomes five-valued (`invalid` added). `parse_manifest` warns on unrecognised top-level keys (coercing them with `str()` — YAML 1.1 renders bare `on`/`off`/`yes`/`no` as booleans, so a mixed-type key set made `sorted` raise and turned the hygiene check into the unnamed 500 it existed to prevent). Catalog `reason`s exit through `_failure_reason`; symlinked manifests are refused for catalog/read parity. Merged with trinity#1884 (landed on `dev` mid-review), which moves the manifest size cap into `parse_manifest` alongside its alias-budget and duplicate-key guards — so ent#126's request-model cap is dropped and `MANIFEST_MAX_BYTES` stays a single definition in `models.py` that both modules import. |
| 2026-07-24 | **trinity-enterprise#124**: deploy orchestration extracted to `system_service.deploy_manifest` (router now a thin HTTP wrapper; `create_agent_fn` seam defaults to the ws-broadcasting `routers/agents` facade); first-run default seed added (`system_seed_service.py`, persisted `first_run_fresh` verdict shared with the Cornelius seeder, bundled `config/manifests/default-system.yaml`, `TRINITY_DEFAULT_SYSTEM_MANIFEST` override/disable). Partial-deploy warning no longer points at #124 for converge support. |
| 2026-02-17 | **ORG-001 Phase 4**: Added tags and System View integration - `default_tags`, `system_view`, per-agent `tags` in manifest. Updated models.py (221-273), system_service.py (configure_tags, create_system_view), routers/systems.py (steps 10-11 in deploy flow). Added response fields `tags_configured`, `system_view_created`. |
| 2026-02-11 | Fixed Docker volume mount path - now mounts to `/home/developer` (not workspace subdirectory) |
| 2026-01-23 | Line number verification: Updated models.py (248-286), systems.py (1-427), MCP tools. Removed outdated audit logging references (not in current implementation). Updated test section with correct class line numbers. |
| 2025-12-30 | Line numbers verified |
| 2025-12-18 | Bug fixes: YAML export serialization (P0), list systems prefix extraction (P1) |
| 2025-12-18 | Phase 3: MCP tools and backend endpoints completed |
| 2025-12-18 | Phase 2: Permissions, folders, schedules, auto-start completed |
| 2025-12-17 | Phase 1: Basic deployment, YAML parsing, conflict resolution |

---

**Last Updated**: 2026-09-18 (trinity-enterprise#454 — teardown's four rendered-UI defects)
**Status**: Complete. Deploy + the post-deploy endpoints + the UI install surface are
OSS; **teardown is entitlement-gated** and its design lives in the private tree.
**Feature Flag**: none on the deploy half (always enabled); the teardown surface is gated
on the `system_teardown` entitlement.
