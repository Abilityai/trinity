# Feature: Platform Settings Management

## Overview

Admin-only page for managing system-wide configuration including API keys (Anthropic, GitHub), Trinity Prompt, email whitelist, SSH access toggle, ops configuration settings, GitHub template configuration (TMPL-001), MCP Server URL (#76), and default avatar generation (AVATAR-003).

## User Stories

| ID | Story | Status |
|----|-------|--------|
| SET-004 | As an admin, I want to set a GitHub PAT for GitHub templates so that I can create agents from private repositories | Implemented |
| SET-005 | As an admin, I want to test GitHub PAT permissions so that I can verify the token has required scopes | Implemented |
| SET-010 | As an admin, I want to view ops configuration so that I can see current thresholds and limits | Implemented |
| SET-011 | As an admin, I want to update ops settings so that I can tune context warnings, cost limits, and other thresholds | Implemented |
| SET-012 | As an admin, I want to reset ops settings to defaults so that I can restore standard configuration | Implemented |
| AVATAR-003 | As an admin, I want to generate default avatars for all agents so that agents without custom avatars get AI-generated ones | Implemented |
| MCP-URL-001 | As an admin, I want to configure the external MCP server URL so that API Keys page shows the correct URL for production deployments | Implemented |

## Entry Points

- **UI**: `src/frontend/src/views/Settings.vue` - Settings page accessible via navigation
- **Route**: `/settings`
- **API Endpoints**:
  - `GET /api/settings` - Get all settings
  - `GET /api/settings/api-keys` - Get API key status
  - `PUT /api/settings/api-keys/github` - Save GitHub PAT
  - `POST /api/settings/api-keys/github/test` - Test GitHub PAT
  - `GET /api/settings/ops/config` - Get ops configuration
  - `PUT /api/settings/ops/config` - Update ops settings
  - `POST /api/settings/ops/reset` - Reset ops to defaults
  - `GET /api/settings/github-templates` - Get GitHub templates config (TMPL-001)
  - `PUT /api/settings/github-templates` - Set GitHub templates (TMPL-001)
  - `DELETE /api/settings/github-templates` - Reset templates to defaults (TMPL-001)
  - `GET /api/settings/mcp-url` - Get MCP URL config (any auth user) (#76)
  - `PUT /api/settings/mcp-url` - Set custom MCP URL (admin-only) (#76)
  - `DELETE /api/settings/mcp-url` - Reset MCP URL to auto-detect (admin-only) (#76)
  - `GET /api/settings/mcp-external-access` - External MCP access state `{enabled, source, env_value, advertised_url, raw_port_bind_address}` (any auth user) (trinity-enterprise#1101)
  - `PUT /api/settings/mcp-external-access` - Turn it on/off, body `{enabled: bool}` (admin-only, audit-logged) (trinity-enterprise#1101)
  - `DELETE /api/settings/mcp-external-access` - Clear the row so `MCP_EXTERNAL_ACCESS` / default decide (admin-only, audit-logged) (trinity-enterprise#1101)
  - `POST /api/agents/avatars/generate-defaults` - Generate avatars for agents without one (AVATAR-003, see [agent-avatars.md](agent-avatars.md))

---

## Frontend Layer

### Components

**Settings.vue** (`src/frontend/src/views/Settings.vue`)

| Section | Lines | Description |
|---------|-------|-------------|
| API Keys Section | 23-221 | Anthropic API key and GitHub PAT configuration |
| GitHub PAT Input | 126-218 | Password input with show/hide toggle, Test and Save buttons |
| Trinity Prompt | 224-289 | Textarea for custom agent instructions |
| Email Whitelist | 291-390 | Table of whitelisted emails with add/remove |
| SSH Access Toggle | 392-430 | Toggle switch for enabling SSH access |
| MCP Server URL | 1089-1149 | Configure external MCP URL with custom/auto-detect badge (#76) |
| External MCP access | `components/settings/McpKeysTab.vue` (MCP Keys tab) | `BaseToggle` (admin) or read-only status line, the source line (settings / environment / default), **Clear** when a Settings value is saved, and an off-state callout in place of the connection snippet; the snippet URL is the server's `advertised_url` (trinity-enterprise#1101) |
| Default Avatars | 1054-1092 | Generate AI avatars for agents without custom ones (AVATAR-003) |

**Key Reactive State**

```javascript
// Settings.vue lines 529-539
const githubPat = ref('')
const showGithubPat = ref(false)
const testingGithubPat = ref(false)
const savingGithubPat = ref(false)
const githubPatTestResult = ref(null)
const githubPatTestMessage = ref('')
const githubPatStatus = ref({
  configured: false,
  masked: null,
  source: null
})

// SSH Access state (lines 542-543)
const sshAccessEnabled = ref(false)
const savingSshAccess = ref(false)

// Default Avatars state (lines 1248-1250)
const generatingDefaultAvatars = ref(false)
const defaultAvatarResult = ref(null)
```

### State Management

**settings.js** (`src/frontend/src/stores/settings.js`)

| Action | Lines | Description |
|--------|-------|-------------|
| `fetchSettings()` | 23-43 | Load all settings from API |
| `getSetting(key)` | 48-60 | Get single setting by key |
| `updateSetting(key, value)` | 66-81 | Update a setting value |
| `deleteSetting(key)` | 87-102 | Delete a setting |

### API Calls

**GitHub PAT Test** (Settings.vue lines 636-675)
```javascript
async function testGithubPat() {
  const response = await axios.post('/api/settings/api-keys/github/test', {
    api_key: githubPat.value
  })
  githubPatTestResult.value = response.data.valid
  githubPatTestMessage.value = response.data.valid
    ? `Valid! GitHub user: ${response.data.username}`
    : response.data.error
}
```

**GitHub PAT Save** (Settings.vue lines 677-707)
```javascript
async function saveGithubPat() {
  const response = await axios.put('/api/settings/api-keys/github', {
    api_key: githubPat.value
  })
  githubPatStatus.value = {
    configured: true,
    masked: response.data.masked,
    source: 'settings'
  }
  // #211: backend auto-propagates the new PAT to running agents.
  // response.data.propagation = {total_running, updated, skipped, failed}
  githubPatPropagation.value = response.data.propagation || null
}
```

**Auto-Propagation on PAT Update (#211)** — When the global PAT is saved, the
backend reuses the agent-side `/api/credentials/read` + `/api/credentials/inject`
endpoints (via `services/github_pat_propagation_service.py`) to merge the new
`GITHUB_PAT` into each running agent's `.env` without a restart. Agents with a
per-agent PAT (#347) are skipped; agents whose `.env` never had `GITHUB_PAT`
are skipped. Delete PAT does NOT propagate. Partial failures are reported per
agent and never block the PAT save.

**Ops Settings Load** (Settings.vue lines 820-829)
```javascript
async function loadOpsSettings() {
  const response = await axios.get('/api/settings/ops/config', {
    headers: authStore.authHeader
  })
  sshAccessEnabled.value = response.data.ssh_access_enabled === 'true'
}
```

**SSH Access Toggle** (Settings.vue lines 831-855)
```javascript
async function toggleSshAccess() {
  const newValue = !sshAccessEnabled.value
  await axios.put('/api/settings/ops/config', {
    settings: {
      ssh_access_enabled: newValue ? 'true' : 'false'
    }
  }, { headers: authStore.authHeader })
  sshAccessEnabled.value = newValue
}
```

**Generate Default Avatars** (Settings.vue lines 1812-1828)
```javascript
async function generateDefaultAvatars() {
  generatingDefaultAvatars.value = true
  defaultAvatarResult.value = null
  const response = await axios.post('/api/agents/avatars/generate-defaults', {}, {
    headers: authStore.authHeader,
    timeout: 300000 // 5 min timeout for sequential generation
  })
  defaultAvatarResult.value = response.data
}
```

Response data shape: `{ message, generated, failed, skipped, agents: [name, ...], errors: [{agent, error}, ...] }`

The UI displays a colored result card: green (all succeeded), yellow (some failed), gray (all skipped). Lists generated agent names and any error details.

Backend endpoint details are documented in [agent-avatars.md](agent-avatars.md) under the "Generate Default Avatars" section.

---

## Backend Layer

### Router: settings.py

`src/backend/routers/settings.py`

| Endpoint | Lines | Handler | Description |
|----------|-------|---------|-------------|
| `GET /api/settings/api-keys` | 100-138 | `get_api_keys_status()` | Get masked status of all API keys |
| `PUT /api/settings/api-keys/github` | 263-295 | `update_github_pat()` | Store GitHub PAT |
| `DELETE /api/settings/api-keys/github` | 298-322 | `delete_github_pat()` | Remove GitHub PAT |
| `POST /api/settings/api-keys/github/test` | 325-422 | `test_github_pat()` | Validate PAT against GitHub API |
| `GET /api/settings/ops/config` | 584-616 | `get_ops_settings()` | Get all ops settings with defaults |
| `PUT /api/settings/ops/config` | 619-650 | `update_ops_settings()` | Update multiple ops settings |
| `POST /api/settings/ops/reset` | 653-678 | `reset_ops_settings()` | Delete all ops settings (revert to defaults) |
| `GET /api/settings` | 75-92 | `get_all_settings()` | List all system settings |
| `PUT /api/settings/{key}` | 537-556 | `update_setting()` | Update single setting by key |
| `PUT /api/settings/api-keys/anthropic` | — | `update_anthropic_key()` | Store the instance Anthropic API key (400s anything not starting `sk-ant-`; AES-256-GCM at rest, ent#435) |
| `DELETE /api/settings/api-keys/anthropic` | — | `delete_anthropic_key()` | Remove the instance Anthropic key (both the encrypted and any legacy cleartext row). **#2572:** when it actually removed something, also runs the credential-less subscription adoption sweep |
| `DELETE /api/settings/{key}` | — | `delete_setting()` | Delete single setting by key. **#2572:** for either Anthropic key alias this is a SECOND clear path — `db.delete_setting` has no delete-side twin of ent#435's write sink guard — so it fires the same sweep |

### Authorization

All settings endpoints require admin role:

```python
# settings.py lines 69-72
def require_admin(current_user: User):
    """Verify user is an admin."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
```

### Business Logic

**GitHub PAT Validation** (settings.py lines 325-422)

1. Validate format (must start with `ghp_` or `github_pat_`)
2. Call GitHub API `/user` endpoint to verify token
3. For fine-grained PATs: Test `/user/repos` for repository access
4. For classic PATs: Check `X-OAuth-Scopes` header for `repo` scope
5. Return username, token type, and permission status

```python
# Determine token type and check permissions
is_fine_grained = key.startswith('github_pat_')
if is_fine_grained:
    # Fine-grained PATs: Test actual permissions
    repos_response = await client.get(
        "https://api.github.com/user/repos",
        headers={"Authorization": f"Bearer {key}"},
        params={"per_page": 1}
    )
    has_repo_access = repos_response.status_code == 200
else:
    # Classic PAT: Check X-OAuth-Scopes header
    scope_header = response.headers.get("X-OAuth-Scopes", "")
    scopes = [s.strip() for s in scope_header.split(",")]
    has_repo_access = "repo" in scopes or "public_repo" in scopes
```

### Ops Settings Defaults

Defined in `src/backend/services/settings_service.py` (lines 23-33):

| Setting Key | Default | Description |
|-------------|---------|-------------|
| `ops_context_warning_threshold` | `"75"` | Context % to trigger warning |
| `ops_context_critical_threshold` | `"90"` | Context % to trigger reset |
| `ops_idle_timeout_minutes` | `"30"` | Minutes before stuck detection |
| `ops_cost_limit_daily_usd` | `"50.0"` | Daily cost limit (0 = unlimited) |
| `ops_max_execution_minutes` | `"10"` | Max chat execution time |
| `ops_alert_suppression_minutes` | `"15"` | Suppress duplicate alerts |
| `ops_log_retention_days` | `"7"` | Days to keep container logs |
| `ops_health_check_interval` | `"60"` | Seconds between health checks |
| `ssh_access_enabled` | `"false"` | Enable SSH access via MCP tool |

---

## Service Layer

### SettingsService

`src/backend/services/settings_service.py`

| Method | Lines | Description |
|--------|-------|-------------|
| `get_setting(key, default)` | 59-62 | Get setting from DB with fallback |
| `get_github_pat()` | 71-76 | Get GitHub PAT (DB or env var) |
| `get_ops_setting(key, as_type)` | 85-100 | Get ops setting with type conversion |

**Hierarchy for API Keys** (ent#435):
1. Encrypted database setting `<key>_encrypted` (AES-256-GCM envelope)
2. Legacy cleartext row `<key>` — **encrypted and deleted on sight**, then returned
3. Environment variable fallback
4. Empty string (not configured)

```python
# settings_service.py — every credential getter is a thin call on this
def get_github_pat(self) -> str:
    return self._resolve_secret_setting('github_pat', 'GITHUB_PAT')
```

Step 2 is not dead code that the one-shot migration made unreachable. A restored
pre-fix backup, a rollback-then-roll-forward, or a direct DB write can all put a
cleartext row back, and the read path is the only thing that would notice — so it
re-encrypts and DELETEs on sight, which makes cleartext *transient by
construction* rather than merely absent at this instant. Steady state pays
nothing: while the encrypted row exists the legacy key is never read.

An unreadable envelope (rotated key, corrupt row) degrades to the **env var**,
not to a legacy cleartext row — falling through to a stale plaintext value would
resurrect a credential the operator had replaced. Reads never raise (a 500 here
would break agent start); writes fail closed (no encryption key ⇒ refuse, never
silently store cleartext).

---

## Data Layer

### Database Schema

**system_settings Table** (`src/backend/database.py` lines 524-528)

```sql
CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
```

### Database Operations

`src/backend/db/settings.py`

| Method | Lines | Description |
|--------|-------|-------------|
| `get_setting(key)` | 31-47 | Get setting by key |
| `get_setting_value(key, default)` | 49-58 | Get just the value |
| `set_setting(key, value)` | 60-83 | Upsert setting — **refuses a cleartext credential write** (ent#435): raises `SecretSettingWriteError` for a registered secret key or any credential-*shaped* key (`*_api_key`/`*_token`/`*_secret`/`*_pat`/`*_password`/`*_credentials`). The guard sits here, not only on the routes, because the generic `PUT /api/settings/{key}` catch-all can address any key and because `system_settings` has more than one writer (`client_portal/db.py` and two enterprise modules each carry their own upsert) |
| `delete_setting(key)` | 85-98 | Delete setting |
| `get_all_settings()` | 100-114 | List all settings |
| `get_settings_dict()` | 116-123 | Get as key-value dict |

**Upsert Pattern**:
```sql
INSERT OR REPLACE INTO system_settings (key, value, updated_at)
VALUES (?, ?, ?)
```

---

## Error Handling

| Error Case | HTTP Status | Message |
|------------|-------------|---------|
| Not admin | 403 | "Admin access required" |
| Invalid PAT format | 400 | "Invalid token format. GitHub PATs start with 'ghp_' or 'github_pat_'" |
| PAT authentication failed | 200 | `{"valid": false, "error": "Invalid Personal Access Token"}` |
| GitHub API error | 200 | `{"valid": false, "error": "GitHub API returned status {code}"}` |
| Request timeout | 200 | `{"valid": false, "error": "Request timed out. Please try again."}` |
| Invalid ops setting key | Ignored | Key ignored in update, returned in `ignored` array |
| Cleartext write to a credential key | 422 | "'{key}' holds a live credential and may not be stored in cleartext (ent#435, CWE-312)…" — names the `<key>_encrypted` destination and the route that writes it |
| Raw write to a `*_encrypted` key | 422 | The value must be an envelope this platform produced; a hand-pasted string would land as a row every reader then fails to decrypt (the #736 A2A-endpoints rationale) |

---

## Security Considerations

1. **Admin-Only Access**: All settings endpoints check `current_user.role == "admin"`
2. **API Key Masking**: Stored keys displayed as `...{last4chars}` via `mask_api_key()`
3. **Key Validation**: PAT format validated before storage (prefix check)
4. **No Key Logging**: API key values never appear in logs
5. **Encrypted at Rest** (ent#435): credential-bearing settings are persisted as
   AES-256-GCM envelopes under `<key>_encrypted` via
   `services/credential_encryption.py`, and the cleartext row is deleted —
   `anthropic_api_key`, `github_pat`, `google_api_key`, `slack_app_token`,
   `slack_client_secret`, `slack_signing_secret`.

   **This bullet used to read "stored in SQLite, not Redis (persistent, encrypted
   at rest if filesystem supports it)", which was the defect stated as a
   feature.** Filesystem-level encryption protects a powered-off disk and nothing
   else: every DB dump, backup, replica and snapshot still carried live
   third-party tokens in the clear — and backups are exactly the artifact most
   likely to travel — while any read path to the database (psql access, a future
   SQLi, a misconfigured BI or monitoring hook) yielded working credentials
   **without** needing `CREDENTIAL_ENCRYPTION_KEY` (CWE-312, ent#435).
   Application-level envelopes are what make the claim true.

   `slack_client_id` is deliberately excluded: an OAuth client_id is a public
   identifier that `slack_service.get_oauth_url` puts verbatim into the
   browser-visible authorize URL. It is a *reviewed* exemption recorded in
   `secret_settings.PUBLIC_CREDENTIAL_SHAPED_KEYS`, not an oversight.

   Encryption protects the database **going forward only** — historical backups
   still hold the plaintext, so upgrading installs must **rotate** the affected
   tokens: [`docs/migrations/SECRET_SETTINGS_ENCRYPTION_2026-08.md`](../../migrations/SECRET_SETTINGS_ENCRYPTION_2026-08.md).
6. **Cleartext writes are refused at the sink** (ent#435), so a new credential
   cannot re-enter through the generic `PUT /api/settings/{key}` catch-all — the
   same door #506, #1609, ent#12, #1644, ent#14 and ent#346 each found open. The
   heuristic half also catches the *next* credential-shaped key nobody has
   registered yet. Guarded against recurrence by
   `tests/unit/test_ent435_settings_sink_guard.py` (AST: every `system_settings`
   writer is gated or listed with the reason it cannot carry a credential).
7. **Environment Fallback**: Can use env vars instead of DB storage for sensitive deployments

---

## GitHub Templates Configuration (TMPL-001)

**Status**: Implemented (2026-03-04)

Admins can configure which GitHub repositories appear as agent templates via the Settings page, replacing the hardcoded `config.py` list.

**The `config.py` default list is EMPTY since #1931.** It shipped a pre-2026 repo set that no install had ever overridden, so every operator browsed the same dead catalog; curation is now an explicit operator act. Consequences, all deliberate:

- The `None` (no DB row) and `[]` (explicit empty) branches now produce the same **catalog**. They still differ in the `source: defaults | settings` badge — which the panel renders as *"No defaults configured"* rather than *"Using defaults"*, because badging an empty set as defaults is a lie (#1931).
- **Reset to Defaults** now reverts to an empty list. The button is already `:disabled` when `source === 'defaults'`, so the empty-state row no longer offers it as an action (it named one the user could not take — the dead end #1931 fixed one click away from the Library's own new empty state).
- Emptying the list removes a **browse** surface, never a **create** capability: `template: github:owner/repo` still resolves through `template_service.get_github_template`'s dynamic branch whether or not the repo is configured. Guarded by `tests/unit/test_1931_empty_github_defaults.py`.
- Side-effect: with no default repos, `GET /api/templates` makes **zero** outbound GitHub calls on a cold metadata cache (`_fetch_all_metadata([])` skips the `if to_fetch:` block entirely, so no ThreadPoolExecutor, no HTTP, no PAT read), where it previously blocked on up to six 10s-timeout requests.

`trinity-enterprise#14` (remote template registry) **has now repointed this seam** — see [template-registry.md](template-registry.md). The constant is kept, not deleted: it is the fail-open FLOOR under the registry, and it still backs the `None`-vs-`[]` fallback above.

### Data Flow

```
Settings.vue (GitHub Templates section)
    |
    GET /api/settings/github-templates
    |
    ├─ DB has config → {source: "settings", templates: [...]}
    └─ No DB config  → {source: "defaults", templates: [] since #1931}
    |
    PUT /api/settings/github-templates
    + Body: {templates: [{github_repo, display_name, description}, ...]}
    |
    └─ SettingsService.set_github_templates() → JSON in system_settings
    |
    DELETE /api/settings/github-templates
    └─ Revert to config.py defaults
```

### Backend Endpoints

| Endpoint | File:Line | Description |
|----------|-----------|-------------|
| `GET /api/settings/github-templates` | `settings.py:657` | Get configured templates (admin) |
| `PUT /api/settings/github-templates` | `settings.py:693` | Set templates list (admin) |
| `DELETE /api/settings/github-templates` | `settings.py:724` | Reset to defaults (admin) |

### Template List Resolution

```python
# routers/templates.py:17-26
@router.get("")
async def list_templates():
    db_templates = get_github_templates_from_db()
    templates = db_templates if db_templates is not None else list(ALL_GITHUB_TEMPLATES)
    templates.sort(...)
    return templates
```

**Priority**: DB-configured list takes full precedence. When set, only DB entries are shown. When deleted, falls back to `config.py` `ALL_GITHUB_TEMPLATES`.

### Service Layer

| Method | File:Line | Description |
|--------|-----------|-------------|
| `get_github_templates()` | `settings_service.py:118` | Get from DB (returns None if not configured) |
| `set_github_templates()` | `settings_service.py:136` | Save as JSON to system_settings |
| `delete_github_templates()` | `settings_service.py:139` | Delete DB config (revert to defaults) |
| `expand_github_template()` | `template_service.py:14` | Convert minimal entry to full template dict |
| `get_github_templates_from_db()` | `template_service.py:35` | Get expanded templates from DB |

### Frontend (Settings.vue)

GitHub Templates section (lines 793-918) with:
- Template list with edit/delete per entry
- Add form (owner/repo input + optional display name)
- "Using defaults" / "Custom config" badge
- "Reset to Defaults" button

### Storage

Templates stored as JSON in `system_settings` table under key `github_templates`:
```json
[
  {"github_repo": "owner/repo", "display_name": "Name", "description": "Desc"},
  ...
]
```

---

## Template Registry (TMPL-002, trinity-enterprise#14)

**Status**: Implemented (2026-08-04)

The runtime SOURCE for the GitHub half of the catalog — a `registry.yaml` fetched
over HTTPS, so curating an install's starter templates is a vendor file edit
rather than a Trinity release. Precedence: **admin DB override (TMPL-001 above)
→ remote registry → bundled `DEFAULT_GITHUB_TEMPLATE_REPOS`**, so a curated
install is unaffected and never even issues the fetch.

| Method | Path | Notes |
|---|---|---|
| `GET` | `/api/settings/template-registry` | `assert_admin`. Config + a live `status` block |
| `PUT` | `/api/settings/template-registry` | `assert_admin` **+ `reject_agent_principal`**. Partial `{url?, enabled?}`; SSRF-validated; audit-logged |
| `DELETE` | `/api/settings/template-registry` | `assert_admin` **+ `reject_agent_principal`**. Reverts to the config default; audit-logged |

Registered **before** the `/{key}` catch-all (Invariant #4); all four registry
keys 422 on the generic `PUT` **and** `DELETE /{key}`. UI:
`components/settings/TemplateRegistryPanel.vue` in the **Agents** tab.

Three things a reader of this file needs, with the full argument in the flow doc:

- **The human gate is load-bearing.** `assert_admin` answers *what role*, never
  *is this a human* — an agent-scoped MCP key resolves to its owner carrying the
  owner's role (trinity-ops-agent#232), and here that would let an agent repoint
  the platform's template registry at a URL it controls.
- **The status block is part of the contract.** Fail-open makes a broken registry
  look exactly like a working empty one from the catalog, so this panel is the
  only place an operator can see it.
- **Two off-switches, asymmetric.** `TEMPLATE_REGISTRY_ENABLED` (env) is a hard
  kill switch no DB row can override; `template_registry_enabled` is the admin
  toggle, default-on. Deliberately not `_resolve_bool_flag` — its env leg is
  opt-in only, so `default=True` would have swallowed the `false` and shipped an
  inert switch (#1039 class).

**Full flow**: [template-registry.md](template-registry.md) — the document schema,
the tolerant reader, the fail-open matrix, the cache semantics, the SSRF gate, and
the `fork_to_own` fail-closed fix.

---

## Retention tab (#1039, trinity-enterprise#671)

Admin-only tab. **Read:** `GET /api/settings/retention` (every edition) — the
effective `windows` + per-window `sources`, the `quotas` block
(`metrics_daily_point_cap` → `{value, source}`; a write budget, not a window),
the #1709 pending approvals and the #2216 `backup` block.
**Write:** only in an edition whose response says `edition: "enterprise"`, through
the entitlement-gated managed retention endpoint; Community renders the windows
read-only under an upgrade hint, and `PUT /api/settings/ops/config` stays the OSS
write path.

**Field model — `src/frontend/src/utils/retentionFields.js`.** One list drives
rendering and saving: the six sibling windows, then **Metric points**
(`metrics_retention_days`, days) and **Metric point quota**
(`metrics_daily_point_cap`, points / agent / day, "0 = unlimited"), both
enterprise-only and both env-backed. The view calls four helpers:

| Helper | Rule |
|---|---|
| `visibleRetentionFields(retention)` | enterprise-only rows render only when the SAME response says `edition: "enterprise"` — nothing pops in after a second async load |
| `isEnvSourced(retention, field)` | an env-backed field whose source is `env` renders read-only with a `BaseBadge` "env" naming the variable and what unsetting it does |
| `retentionFormFromStatus(retention)` | pre-fills the form and is the snapshot Save diffs against |
| `retentionSaveBody(fields, form, loaded, retention)` | only changed fields; never an env-sourced one; the number as typed (never `parseInt`, which turns `1e22` into `1`) |

Save is disabled until something changed, and the first new edit clears "Saved". A rejected save (a named 422 such as an
out-of-bounds quota) renders in an `InlineError` beside Save and leaves the form in
place — it used to replace the whole panel. Tests:
`src/frontend/tests/unit/retentionFields.spec.js`,
`tests/unit/test_ent671_retention_metric_rows.py`,
`src/frontend/e2e/settings-retention-metric-rows.spec.js` (route-mocked, `@smoke`).
The knobs themselves: [agent-custom-metrics.md](agent-custom-metrics.md).

---

## External MCP access (trinity-enterprise#1101)

Instance-wide switch: may clients outside the server reach `/mcp`? Off on a fresh install; agents are never affected.

| Route | Auth | Does |
|---|---|---|
| `GET /api/settings/mcp-external-access` | any authenticated user | `{enabled, source, env_value, advertised_url, raw_port_bind_address}` — `source` is `settings` \| `environment` \| `default`; `env_value` is the raw `MCP_EXTERNAL_ACCESS` even when a row overrides it; `raw_port_bind_address` is `MCP_BIND_ADDRESS` (null = every interface) |
| `PUT /api/settings/mcp-external-access` | `assert_admin` | writes `system_settings['mcp_external_access']` (`StrictBool` body), audit `CONFIGURATION`/`settings_change` |
| `DELETE /api/settings/mcp-external-access` | `assert_admin` | deletes the row; audited when one was removed |

All three live in `routers/settings/mcp_url.py` (above the `/{key}` catch-all, which refuses this key with 422). Resolution: `settings_service.is_mcp_external_access_enabled()` — row (both directions) → `MCP_EXTERNAL_ACCESS` opt-in → off. Upgraded installs get the row `'true'` from the `mcp_external_access_backfill` migration (SQLite) / Alembic `0118_mcp_external_access_backfill`, written only when a `users` row exists. The MCP server enforces it — off-box `/mcp` → `403 external_mcp_access_off`, no verdict → `503 external_mcp_access_unverified` — reading `GET /api/internal/mcp-external-access`; see [mcp-server.md](../architecture/mcp-server.md) and `requirements/mcp.md` §7.8.

**UI row.** Settings → MCP Keys (`McpKeysTab.vue`): `fetchExternalAccess()` on mount (alongside the key list); the block renders only once loaded, so a fresh page never flashes "off". Admins get the `BaseToggle` (`setExternalAccess` → PUT) and **Clear** when `source === 'settings'` (`clearExternalAccess` → DELETE); others see a read-only label. Source line: "On — set here", "On — `MCP_EXTERNAL_ACCESS=true` in the environment; a value saved here overrides it", "Off — set here; agents are unaffected", "Off — default for a fresh install; agents are unaffected". Off → a warning callout replaces the connection snippet, and the new-key dialog's config is prefixed with the same warning. A failed write shows the backend `detail` inline. The exposed-agent panel (`McpExposedPanel.vue`) reads `ConnectorStatus.external_access` and disables **Copy connection config** / **Regenerate & copy** with the reason when it is explicitly `enabled: false`. Tests: `tests/unit/test_ent1101_external_mcp_access.py`, `src/frontend/tests/unit/mcpKeysExternalAccess.mount.spec.js`, `src/frontend/tests/unit/mcpExposedPanelExternalAccess.spec.js`.

---

## Navbar subtitle (NAV-SUBTITLE-001)

A short plain-text co-branding line under the "Trinity" name in the top bar (e.g. "with Acme"), replacing reverse-proxy CSS injection.

| Route | Auth | Does |
|---|---|---|
| `GET /api/auth/mode` | none | carries `nav_subtitle` — the resolved value; `""` on any resolver fault, never a failed mode read |
| `PUT /api/settings/nav-subtitle` | `require_admin` | `{value}` → `branding_service.set_nav_subtitle` (validate, store, or delete the row when empty); 422 names the rule; audit `CONFIGURATION`/`nav_subtitle_change`; answers `{nav_subtitle, source: setting\|env\|none, max_length: 40}` |

Rules live in `services/branding_service.py`: trimmed, ≤40 characters, and no Cc / Cf / Zl / Zp character (control, bidi override, zero-width, line/paragraph separator). Resolution: `system_settings['nav_subtitle']` → `TRINITY_NAV_SUBTITLE` (forwarded by all three compose files) → `""`, each tier re-validated on read and skipped with a warning when invalid. The route is in `routers/settings/branding.py`, above the `/{key}` catch-all, which refuses the key with a 422 pointing at it. No schema change — the value is an ordinary `system_settings` row.

**UI.** `authStore.detectAuthMode()` (start-up, before login) stores `navSubtitle`; `NavBar.vue` renders it under the title by interpolation (title colour on the column, the line at `opacity-50`, `forced-colors:opacity-100`, 11px/500, no wrap), nothing when empty. Settings → General → **Navbar subtitle** (`components/settings/NavSubtitlePanel.vue`) opens pre-filled from the store, caps the input at 40, saves through the route and calls `authStore.setNavSubtitle` so the bar updates live; a refused save shows in an `InlineError`. Other open tabs pick the change up on their next full load. Tests: `tests/unit/test_nav_subtitle.py`, `src/frontend/tests/unit/navBarSubtitle.mount.spec.js`, `src/frontend/tests/unit/navSubtitlePanel.mount.spec.js`.

---

## Instance branding (BRANDING-001)

Product name, short name, sign-in tagline, help link, footer line, accent and anchor colours, logos (light/dark) and favicon — configured without rebuilding images. Requirement: [infrastructure.md § BRANDING-001](../requirements/infrastructure.md).

| Route | Auth | Does |
|---|---|---|
| `GET /api/branding` | none | `branding_service.public_branding()`; stock on any fault, `Cache-Control: no-cache` |
| `GET /api/branding/assets/{slot}` | none | `branding_service.read_asset(slot)` — re-validated on read; `nosniff`, sandbox CSP, ETag/304 |
| `GET /api/settings/branding` | `require_admin` | `admin_branding()` — stored values, effective, sources, assets, limits |
| `PUT /api/settings/branding` | `require_admin` | `BrandingUpdate` (extra=forbid) → `set_branding` (validate all, then one row `branding`, or delete it); audited `branding_change` |
| `PUT`/`DELETE /api/settings/branding/assets/{slot}` | `require_admin` | read ≤ cap+1 bytes (413) → `set_asset` (`utils/brand_assets.validate_asset`, atomic write to `/data/branding/<slot>`) / `delete_asset`; audited |

**Resolution, per field:** admin setting → `TRINITY_BRANDING_DIR/branding.json` (asset fields name a file in that directory; a name with a separator or leading dot is refused) → stock. Each tier re-validated on read; invalid input is warned and skipped.

**Accent:** `utils/brand_color.derive_scale` keeps the picked hue/saturation and matches the stock indigo luminance step for step (bisection on HSL lightness, monotonic for fixed hue/saturation), so WCAG ratios against every ground are the stock ones ± rounding (`test_branding.py::TestAccentScale`).

**Anchor:** `utils/brand_color.anchor_tokens` returns the ground and two inks (`ink`: white or gray-900, else white/black, whichever reaches 4.5:1; `ink_muted`: blended ≤30% toward the ground while ≥4.5:1) as channels, with ratios and `ink_is_light`. The store writes them with `utils/brandTheme.applyAnchor` (all three variables and the `data-brand-anchor` root marker, or none); `NavBar.vue`/`NavSheet.vue`/`views/Login.vue` pick a stock or anchor class arm, and `FleetGrid.vue` fills `.gv-zonehead` under `:root[data-brand-anchor]` (`test_branding.py::TestAnchorTokens`, `brandingSurfaces.mount.spec.js`, `brandAnchorZones.spec.js`).

**SVG gate** (`utils/brand_assets.py`): refuse DOCTYPE/ENTITY, any PI but the XML declaration, non-SVG root, elements outside a static-drawing allowlist, `on*` attributes, `xml:base`, a backslash (CSS escape) in any attribute value, non-`#` hrefs, non-`#` `url()`, `javascript:`/`vbscript:`/`data:` values, and SVG/XHTML elements inside `<metadata>`.

**Frontend:** see [frontend.md § Instance branding](../architecture/frontend.md). Asset URLs carry no file extension because the frontend nginx's static-file regex location (`\.(svg|png|ico|…)$`) wins over `/api/`.

---

## Related Flows

- **Downstream**: [template-registry.md](template-registry.md) - Remote registry for the GitHub half of the catalog (TMPL-002)
- **Upstream**: [first-time-setup.md](first-time-setup.md) - Initial admin password and API key configuration
- **Downstream**: [template-processing.md](template-processing.md) - Uses GitHub PAT for private repo cloning
- **Downstream**: [library-page.md](library-page.md) - Library page (formerly Templates, ent#263) uses configured list
- **Related**: [internal-system-agent.md](internal-system-agent.md) - Ops settings affect fleet health checks
- **Related**: [ssh-access.md](ssh-access.md) - `ssh_access_enabled` setting controls MCP tool availability
- **Related**: [agent-avatars.md](agent-avatars.md) - Default avatar generation endpoint and image generation pipeline (AVATAR-003)
- **Downstream**: [subscription-management.md](subscription-management.md) - Deleting the instance Anthropic API key runs the #2572 credential-less adoption sweep: every agent the platform can no longer authenticate adopts an available Claude subscription. Best-effort and gated on the deletion having removed something — it never fails the deletion, and it is inert while any key still resolves (including the `ANTHROPIC_API_KEY` environment fallback this route reports as `fallback_configured`). **Both** clear paths are hooked, the dedicated route and the generic `DELETE /{key}`

---

## Testing

### Prerequisites
- Trinity platform running locally
- Admin user account

### Test Steps

**SET-004: Set GitHub PAT**

| Step | Action | Expected | Verify |
|------|--------|----------|--------|
| 1 | Navigate to Settings page | Page loads with API Keys section | Check URL is `/settings` |
| 2 | Enter valid GitHub PAT in input | Input accepts value | Value appears (masked by default) |
| 3 | Click "Save" button | Save spinner, then success message | Green "Settings saved" toast |
| 4 | Refresh page | Status shows "Configured (from settings)" | Green checkmark visible |

**SET-005: Test GitHub PAT Permissions**

| Step | Action | Expected | Verify |
|------|--------|----------|--------|
| 1 | Enter GitHub PAT | Input accepts value | Value visible if show toggle on |
| 2 | Click "Test" button | Spinner while testing | API call to GitHub visible in Network tab |
| 3a | Valid PAT with repo scope | Green checkmark, username displayed | Message shows "Valid! GitHub user: {username}. Has repo scope" |
| 3b | Valid PAT without repo scope | Yellow warning | Message shows "Missing repo scope" |
| 3c | Invalid PAT | Red X | Message shows "Invalid Personal Access Token" |

**SET-010: View Ops Configuration**

| Step | Action | Expected | Verify |
|------|--------|----------|--------|
| 1 | Navigate to Settings | SSH Access toggle visible | Toggle shows current state |
| 2 | Check API response | `GET /api/settings/ops/config` returns all ops settings | Response includes `ssh_access_enabled` |

**SET-011: Update Ops Settings**

| Step | Action | Expected | Verify |
|------|--------|----------|--------|
| 1 | Toggle SSH Access switch | Toggle changes state | Success message appears |
| 2 | Verify API call | `PUT /api/settings/ops/config` sent | Body contains `{"settings": {"ssh_access_enabled": "true"}}` |
| 3 | Refresh page | Toggle retains new state | State persisted |

**SET-012: Reset Ops to Defaults**

| Step | Action | Expected | Verify |
|------|--------|----------|--------|
| 1 | Call reset API directly | `POST /api/settings/ops/reset` | Response shows `{"success": true, "reset": [...]}` |
| 2 | Verify ops settings | `GET /api/settings/ops/config` | All values show `is_default: true` |

**AVATAR-003: Generate Default Avatars**

| Step | Action | Expected | Verify |
|------|--------|----------|--------|
| 1 | Navigate to Settings page | "Default Avatars" card visible after Skills Library | Card has "Generate Default Avatars" button |
| 2 | Click "Generate Default Avatars" | Button shows spinner and "Generating..." text | Button is disabled while generating |
| 3a | Agents without avatars exist | Green result card showing generated count and agent names | `generated > 0` in response |
| 3b | All agents already have avatars | Gray result card showing "all agents already have avatars" | `skipped > 0`, `generated === 0` |
| 4 | Non-admin user | Endpoint returns 403 | "Admin access required" or "Not enough permissions" |

### Edge Cases

1. **Empty PAT**: Save button should be disabled
2. **Network Error During Test**: Error message displayed, no crash
3. **Concurrent Admin Updates**: Last write wins (no locking)
4. **Invalid Setting Key in Update**: Key ignored, warning returned

### Status

| Test Case | Status |
|-----------|--------|
| SET-004 | Implemented |
| SET-005 | Implemented |
| SET-010 | Implemented |
| SET-011 | Implemented |
| SET-012 | Implemented |
| AVATAR-003 | Implemented |

---

## Revision History

| Date | Change |
|------|--------|
| 2026-11-05 | **External MCP access (trinity-enterprise#1101)**: three `/api/settings/mcp-external-access` routes in Entry Points, the MCP Keys UI row, and a new section (resolution, migration, the UI states). |
| 2026-09-29 | **Retention tab (trinity-enterprise#671)**: new section — the `quotas` block, the metric-point rows, the `utils/retentionFields.js` field model (changed-fields-only Save, env-sourced rows read-only, edition-gated rows) and the inline save error. |
| 2026-08-04 | **TMPL-002 Remote Template Registry (trinity-enterprise#14)**: new section + endpoint table for `GET/PUT/DELETE /api/settings/template-registry`; the TMPL-001 section's *"ent#14 will repoint this seam"* sentence is now past tense and names the constant as the fail-open floor. Full vertical in the new [template-registry.md](template-registry.md). |
| 2026-03-08 | **AVATAR-003 Default Avatars**: Added Default Avatars card documentation. New UI section (lines 1054-1092), state refs, generateDefaultAvatars() method, test case. Backend endpoint documented in agent-avatars.md. |
| 2026-03-04 | **TMPL-001 GitHub Templates Configuration**: Added admin UI and API endpoints for configuring which GitHub repos appear as agent templates. New section with data flow, endpoints, service layer, and storage details. Updated overview, entry points, related flows. |
| 2026-01-13 | Initial documentation for Platform Settings feature flow |
