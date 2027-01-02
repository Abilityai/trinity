# Requirements — Content & File Management, Image Gen, Avatars, Runtime Data

> Part of Trinity's requirements set. Index & write-path rule: [requirements.md](../requirements.md).

---

## 13. Content & File Management

### 13.1 Per-Agent File Manager
- **Status**: ✅ Implemented (Updated 2026-05-19, Issues #51, #37)
- **Description**: Full-featured file manager in AgentDetail Files tab with two-panel layout (tree + preview)
- **Key Features**: Tree view with search, image/video/audio/PDF/text preview, inline text editing, create folder (into selected directory or workspace root; nested via `/`), delete with protected path warnings, show hidden files toggle
- **Components**: Reuses `file-manager/FileTreeNode.vue` and `file-manager/FilePreview.vue`
- **Backend deny list on writes AND deletes** (#590, trinity-enterprise#792): `PUT /files`, `POST /files/mkdir` and `DELETE /files` refuse credential / runtime-config / Trinity-managed paths (403) before proxying. DELETE also refuses any directory that holds one (`.ssh`, `.claude`, the home dir), since deleting it removes them; deleting a directory that merely contains a basename-protected file (`.env`) is not refused. Paths are normalised before matching (any run of leading slashes reads as one) and the agent is sent the normalised path that was checked. The write list also holds the agents' runtime config files: `~/.claude.json`, `~/.claude/.credentials.json`, `~/.gemini/settings.json` and `~/.tmp/codex/*` (the Codex runtime's login and MCP config). Deleting `.tmp` (or `.tmp/codex`) through the Files routes is therefore refused; a `.credentials.json` name is refused by the agent server wherever it sits.
- **Credential files are owner-tier for reads** (trinity-enterprise#819): `GET /files/download` and `GET /files/preview` refuse an owner-tier path with 403 `owner_tier_path` unless the caller is a person (a signed-in session or the person's own user-scoped key) who passes the owner tier (the agent's owner, or an admin). Agent, system, connector, portal-delegate and ops keys get 403 `person_required` on these paths.
  - The owner-tier set: every path on the write list's credential part (`.env`, `.env.*`, `.mcp.json`, `.mcp.json.template`, `.credentials.enc`, `.ssh/*`, `.aws/*`, `.gcp/*`, `.claude/settings.json`, `.claude/settings.local.json`, `.git/config` and the runtime config files above); the `/proc/*` and `/dev/*` prefixes (other spellings of a home-dir path); the Trinity-managed copies `.trinity/git-credential` and `.trinity/backup/*`; the agent's run records `.trinity/retained-results/*`, `.trinity/pending-results/*` and `.trinity/pending-pull-results/*`, and OpenCode's runtime folder `.tmp/opencode/*` (trinity-enterprise#1863); and the secret file classes `.kube/config`, `.config/gcloud/*`, `*.key`, `*.pem`, `*.p12`, `*.pfx`. Basename patterns match anywhere; directory patterns are home-anchored. An empty path is owner-tier (fails closed).
  - Every other path keeps the accessor tier. `.trinity/*` stays readable at the accessor tier except the Trinity-managed copies and the run records above, so the pipeline reads (`.trinity/pipelines`, `.trinity/pipeline-state`) work for anyone with access.
  - Named asymmetries: `.trinity/*`, `.git/*` (except `.git/config`), `.gitignore`, `/etc/*` and `/sys/*` are write-protected but readable at the accessor tier; reading the secret file classes and OpenCode's runtime folder is owner-tier, and the per-verb tier follows separately; `.env.*` makes `.env.example`-style files owner-tier to read anywhere.
  - A path containing a NUL byte is refused with 400 `invalid_path` for every caller, before the agent is called. Paths are normalised before matching, and the agent is sent the normalised path.
  - Audited: every refused owner-tier read (`file_read_refused`), and every allowed owner-tier read by anyone other than the agent's owner in a signed-in session (`file_read_allowed`). An audit failure never changes the answer.
  - A shared user can chat with the agent and open its other files, and the agent keeps using its credentials; credential files are owner-tier. Managing credentials (set, inject, import, export) was already owner-only. The refusal message says to ask the agent's owner or an admin.
  - The rule is a Files-route rule; it does not describe what an agent may print in chat. The full per-verb tier follows separately.
- **Download and preview never follow a link** (trinity-enterprise#819): the agent server opens the requested path one component at a time without following any link, and serves the file it opened, up to the size it had when opened. A path that is a link, or passes through one, is refused with 403 `resolved_path_mismatch` for every caller, the owner and the platform's own reads included; the backend records the refusal as `file_read_refused`. A platform read that meets such a link logs a warning naming the file. Templates ship real files at the paths the platform reads (`CLAUDE.md`, `template.yaml`, dashboard images): a linked `CLAUDE.md` stops receiving the refreshed Platform Skills section.
- **Agents on an older base image**: the backend checks whether the agent server opens reads without following links, and caches a conclusive answer per container and image (an exec error or timeout is checked again on the next read). On an agent that does not, download and preview by anyone below the owner tier are refused with 403 `agent_restart_required` until the agent is stopped and started through Trinity (which recreates it on the current image). Only a person who is the owner or an admin skips the check; agent keys are refused like any caller below the owner tier until the restart. Each refusal is logged with a running count.
- **Flow**: `docs/memory/feature-flows/file-browser.md`

### 13.2 File Manager Page (Standalone - Deprecated)
- **Status**: 🗄️ Deprecated (2026-03-03, Issue #51)
- **Description**: Former dedicated `/files` page replaced by per-agent Files tab. Route removed, component preserved.
- **Flow**: `docs/memory/feature-flows/file-manager.md`

### 13.3 Content Folder Convention
- **Status**: ✅ Implemented (2025-12-27)
- **Description**: `content/` directory gitignored by default for large generated assets

### 13.4 Agent Dashboard
- **Status**: ✅ Implemented (2026-01-12, Updated 2026-02-23)
- **Description**: Agent-defined dashboard via `dashboard.yaml` with widget system
- **Key Features**: 11 widget types — the closed set `metric`, `status`, `progress`, `text`, `markdown`, `table`, `list`, `link`, `image`, `divider`, `spacer` (no chart/badge/countdown type exists — #2110; trends are DASH-001 sparklines on metric/progress widgets keyed by a stable `id`), auto-refresh, historical tracking with sparklines (DASH-001), platform metrics injection. A `link` widget's `url` is an http(s) address, a path in the Trinity app, or a `mailto:`/`tel:` address: the agent strips any other widget with a warning, and the Dashboard tab never makes any other address a link, whatever the file or the cache holds
- **DASH-001 Enhancements** (2026-02-23):
  - Historical value tracking in `agent_dashboard_values` table
  - Sparkline charts showing metric trends
  - Trend indicators (up/down/stable with percentage)
  - Auto-injected platform metrics section (Tasks 24h, Success Rate, Cost, Health)
  - Query params: `include_history`, `history_hours`, `include_platform_metrics`
- **Allowlist parity** (#2110): the backend D-002 set, the agent-server gate that strips unknown widgets, and the renderer chain are pinned together by `tests/unit/test_2110_widget_type_parity.py`
- **Flow**: `docs/memory/feature-flows/agent-dashboard.md`

### 13.5 Tasks Tab
- **Status**: ✅ Implemented
- **Description**: Unified task execution UI in Agent Detail page
- **Key Features**: Trigger manual tasks, monitor queue, view history, stop running tasks, make repeatable
- **Flow**: `docs/memory/feature-flows/tasks-tab.md`

### 13.6 Execution Log Viewer
- **Status**: ✅ Implemented
- **Description**: Modal for viewing Claude Code execution transcripts
- **Flow**: `docs/memory/feature-flows/execution-log-viewer.md`

### 13.7 Execution Detail Page
- **Status**: ✅ Implemented (2026-01-10)
- **Description**: Dedicated page for execution details with metadata, timestamps, transcript
- **Flow**: `docs/memory/feature-flows/execution-detail-page.md`

### 13.8 Live Execution Streaming
- **Status**: ✅ Implemented (2026-01-13), hardened (2026-03-13)
- **Description**: Real-time streaming of Claude Code execution logs to the Execution Detail page
- **Key Features**:
  - SSE streaming from agent server through backend proxy
  - Live log display with auto-scroll
  - "Live" indicator for running executions
  - "Live" button in TasksPanel (green pulsing badge) for running tasks
  - Stop button integration
  - Late joiner support (buffered entries)
  - Polling fallback when stream ends prematurely (race condition recovery)
  - Connect timeout on backend SSE proxy (prevents indefinite hang)
  - User-visible stream error banner with retry button
- **Spec**: `docs/requirements/LIVE_EXECUTION_STREAMING.md`

### 13.9 Continue Execution as Chat (EXEC-023)
- **Status**: ✅ Implemented (2026-02-20)
- **Priority**: MEDIUM
- **Description**: Resume failed or completed executions as interactive chat conversations with full context preservation
- **Key Features**:
  - Store Claude Code `session_id` in execution records
  - "Continue as Chat" button on Execution Detail page
  - Uses `--resume {session_id}` for native Claude Code session continuity
  - Full 150K+ token context available without copying/injection
  - Resume banner in Chat tab showing execution context
- **Spec**: `docs/requirements/CONTINUE_EXECUTION_AS_CHAT.md`

### 13.10 Outbound File Sharing (FILES-001)
- **Status**: ✅ Implemented (2026-04-24)
- **Requirement ID**: FILES-001
- **GitHub Issue**: #295
- **Priority**: P1
- **Description**: Agents publish files to a public download URL with token-based auth, 7-day default expiration, and inheritance of the agent's channel-access policy. The URL is a universal delivery mechanism that works across web, Slack, Telegram, WhatsApp, and email — replacing fragile per-channel workarounds.
- **Key Features**:
  - Per-agent opt-in toggle + Docker volume `agent-{name}-public` mounted at `/home/developer/public/`
  - `share_file` MCP tool (agent-scoped) — publishes a file and returns a download URL
  - MCP-path endpoint `POST /api/agents/{name}/shared-files` (owner/admin or agent-scoped key)
  - Public download endpoint `GET /api/files/{file_id}?sig={token}` (+ `HEAD`) — 192-bit signed token, constant-time compare, streaming, `X-Content-Type-Options: nosniff`, audit logged as `file_share_download`. **Disposition is an allowlist decided by the server** (ent#461): `inline` only for `_INLINE_SAFE_TYPES` (audio/video/image/PDF), `attachment` for everything else — `text/html`, `application/xhtml+xml` and `image/svg+xml` included. A requester may pass **`?download=1`, which is ONE-WAY**: it can only force `attachment` (#2582), never `inline`. Parsed tolerantly (`Optional[str]` + truthy check), so a malformed `?download=` on a link opened from Telegram/iOS is ignored rather than 422'd
  - List / revoke endpoints for the owner (`GET` / `DELETE /api/agents/{name}/shared-files[/{id}]`)
  - UI panel in Agent Detail → **Settings › Channels** (toggle, quota, table, copy URL, revoke)
  - File validation: relative path only, no `..` escapes, 50 MB per file, 500 MB per-agent quota, magic-byte MIME detection with executable blocklist (PE/ELF/Mach-O/shebang)
  - Agent delete cascades: DB rows + on-disk files + Docker volume all removed
  - Agent rename cascades: `rename_agent()` in `db/agent_settings/metadata.py` updates our table
  - **A shared file is for the person the turn was for (trinity-enterprise#549, ✅ 2026-09-21).** The platform decides the addressee from the turn; the agent does not choose. A Workspace chat or a room turn with Ada → Ada; a WhatsApp / Telegram / Slack conversation → that channel identity, and Ada's Files tab when she is a verified speaker in a one-to-one chat (never in a group, where the verified email is the unlocker's, not the speaker's); a schedule, operator chat, MCP call, loop or agent-to-agent call → the owner only. The Workspace Files tab lists what is addressed to the viewer (the agent's owner also reads the owner-only files); the owner's Sharing panel lists everything and says who each file is for — to the owner in the UI; a key-authenticated caller of that list (any MCP scope, present or future) sees the rows but neither *who* nor *whether* they were addressed — `addressed_to`, `addressed_to_channel` and `audience_source` are all withheld (#2955). One normaliser (`utils/addressee.py`) serves every writer, the reader and both `audience_email` request validators. One override: `audience_email` names a different person on the agent's roster, and an off-roster address is refused by name (`AUDIENCE_NOT_ON_ROSTER`), never silently widened. Existing shares become owner-only — their recipient is unknowable, and every share expires within seven days. Deciding *which turn a share came from* needs positive evidence (the agent's own key and an `execution_id` of its own); without it the file is the owner's, and the tool result says so (`visible_to_requester: false` + `visibility_note`). Unchanged: the `?sig=` link is a bearer credential — the audience governs the listing, not the download. Out of scope: a user sharing a file onward (ent#633), per-file ACLs (ent#484 / ent#489).
- **Database**: `agent_shared_files` table (+ `addressed_to_email` / `addressed_to_channel` / `audience_source`, ent#549 — nullable, no backfill, dual-track) + `agent_ownership.file_sharing_enabled` column (FK `ON DELETE CASCADE ON UPDATE CASCADE`, though enforcement is via the manual-cascade pattern used platform-wide)
- **Security (audited)**: path traversal rejection, filesystem isolation (backend never mounts agent workspace; `docker get_archive` only pulls the agent-named file), agent-scope defense (agent-scoped MCP keys can't share files for a different agent), no `download_token` param name (renamed to `sig` to avoid credential-sanitizer redaction)
- **Deferred (tracked for future)**: one-time download links (schema columns retained), platform-wide storage cap, streaming tar extraction, UUID-prefix directory sharding, dedicated rate-limit bucket
- **Design doc**: `docs/drafts/amazing-file-outbound.md`
- **Flow**: `docs/memory/feature-flows/file-sharing-outbound.md`

---

## 24. Platform Image Generation (IMG-001)

> **Design**: Platform-level image generation service using Gemini. Two-step pipeline:
> prompt refinement (Gemini 2.5 Flash text) + image generation (Gemini 2.5 Flash Image).

### 24.1 Image Generation Service
- **Status**: ✅ Implemented (2026-03-07)
- **Requirement ID**: IMG-001
- **Description**: Core service for generating images from text prompts
- **Key Features**:
  - Two-step pipeline: prompt refinement → image generation
  - Use-case-specific best practices (general, thumbnail, diagram, social)
  - Configurable aspect ratios (1:1, 16:9, 9:16, 4:3, 3:4, 3:2, 2:3)
  - Optional prompt refinement bypass
  - Singleton pattern, httpx async client
- **Config**: `GEMINI_API_KEY` environment variable

### 24.2 REST Endpoints
- **Status**: ✅ Implemented (2026-03-07)
- **Requirement ID**: IMG-001
- **Description**: REST API for image generation
- **Endpoints**:
  - `POST /api/images/generate` — Generate image from prompt (JWT required)
  - `GET /api/images/models` — List available models and options (JWT required)

### 24.3 Future: MCP Tools
- **Status**: ⏳ Not Started
- **Description**: MCP tools for agents to generate images

### 24.4 Future: Frontend UI
- **Status**: ⏳ Not Started
- **Description**: UI for image generation in agent detail or standalone page

---

## 25. AI-Generated Agent Avatars (AVATAR-001)

> **Design**: AI-generated circular avatars for agents using the existing Gemini image generation service.
> Users provide an identity prompt, the platform generates a consistent avatar cached on disk.

### 25.1 Avatar Generation
- **Status**: ✅ Implemented (2026-03-07)
- **Requirement ID**: AVATAR-001
- **Description**: Generate agent avatars from identity prompts using Gemini image service
- **Key Features**:
  - Identity prompt stored in DB (avatar_identity_prompt column)
  - Avatar use case in image generation prompts (optimized for circular crop, bold colors, digital illustration)
  - PNG cached at /data/avatars/{agent_name}.png
  - Cache-busting via avatar_updated_at timestamp

### 25.2 Avatar REST API
- **Status**: ✅ Implemented (2026-03-07)
- **Requirement ID**: AVATAR-001
- **Endpoints**:
  - `GET /api/agents/{name}/avatar` — Serve cached PNG (JWT, access check)
  - `GET /api/agents/{name}/avatar/identity` — Get identity prompt + metadata (JWT, access check)
  - `POST /api/agents/{name}/avatar/generate` — Generate avatar (JWT, owner only)
  - `DELETE /api/agents/{name}/avatar` — Remove avatar (JWT, owner only)

### 25.3 Avatar UI Components
- **Status**: ✅ Implemented (2026-03-07)
- **Requirement ID**: AVATAR-001
- **Description**: Reusable avatar component with fallback, shown across all agent surfaces
- **Components**:
  - `AgentAvatar.vue` — Circular avatar with gradient+initials fallback (sm/md/lg/xl sizes)
  - `AvatarGenerateModal.vue` — Modal for generating/removing avatars
- **Integration**: AgentHeader, AgentNode (dashboard), Agents list (3 layouts)

### 25.4 Avatar Lifecycle
- **Status**: ✅ Implemented (2026-03-07)
- **Requirement ID**: AVATAR-001
- **Description**: Avatar files cleaned up on agent delete, renamed on agent rename

### 25.5 Owner-Uploaded Avatar
- **Status**: ✅ Implemented (2026-12-05)
- **Requirement ID**: AVATAR-004
- **Description**: An agent's owner sets its avatar from an image file (a logo, a photo) instead of a prompt — the only way to show a real logo, and the only way to set a face on an install with no image-generation key.
- **Acceptance criteria**:
  - `PUT /api/agents/{name}/avatar`, multipart, one part named `file`; owner or admin (uniform 404 otherwise), and a person only — agent-, system- and connector-scoped keys are refused (403)
  - PNG, JPEG or WebP; at most 2 MB (413) and 4096×4096 (413, read from the header before any decode); anything else 400
  - Always decoded and re-encoded to a ≤512px WebP — never stored or served as uploaded
  - A refused upload leaves the previous avatar, reference and emotions untouched
  - Stored as a kept avatar (`is_default_avatar = 0`): Generate Default Avatars leaves it alone
  - The identity prompt is kept (seeded when absent, so `avatar_url` resolves); the Gemini reference and emotion variants are removed with the replaced face
  - UI: **Upload image** in the avatar modal opened from the agent header and Settings › General › Identity › Avatar; type and size pre-checked client-side
  - No MCP tool (UI and owner REST surface)
- **Flow**: [agent-avatars.md](../feature-flows/agent-avatars.md#owner-upload-avatar-004)

---

## 41. Agent Runtime Data — `data_paths` + Snapshot/Export (#1169)

### 41.1 Declared Data Paths over the Existing Home Volume (#1169 — PR1)

Agents accumulate runtime data (SQLite DBs, datasets) that can't live in the
git-synced template repo (bloat) yet must survive container lifecycle events and
be portable to another Trinity instance. The agent home directory
(`/home/developer`) is **already** a persistent named Docker volume
(`agent-{name}-workspace`) that survives recreate, image upgrade, template
re-pull, and subscription auto-switch — so data dropped under
`/home/developer/data` is already durable today. This feature therefore reduces
to a **declaration** (`data_paths`) plus a real **snapshot/export/import**
capability over that existing volume — **no separate volume, no platform schema
change** (snapshots are filesystem artifacts; audit rides the existing
`audit_log`). Schema-free by design, to stay decoupled from the in-flight
SQLite→PostgreSQL migration (#1183).

**Functional requirements:**
- **FR-1 — Declaration:** a template may declare `data_paths:` (a list of globs
  under `data/`) in `template.yaml`. At creation, the backend materializes
  `~/.trinity/data-paths.yaml` inside the agent (quoted-heredoc write, glob-safe),
  mirroring the S4 persistent-state pattern. Opt-in — default `[]` (no file, no
  side effects when undeclared).
- **FR-2 — Durability:** declared data lives under `/home/developer/data` on the
  existing persistent home volume; no new volume is created. (Met by reuse.)
- **FR-3 — Gitignore:** when `data_paths` is non-empty, the declared paths and the
  `data/` root are appended to the **agent's own** `.gitignore` (idempotent
  `grep -qxF` merge) so runtime data is never committed. The fleet-wide ignore
  list is untouched.
- **FR-4 — On-demand export:** `POST /api/agents/{name}/data/export` (owner/admin)
  streams a tar of `/home/developer/data` (via `get_archive`, no workspace mount)
  to a temp file under `/data`, then returns it as a `StreamingResponse`. A
  configurable size cap (`AGENT_DATA_EXPORT_MAX_BYTES`) returns **413** on
  overflow. The tar embeds a self-describing **manifest** (`data-paths.yaml` +
  agent/version metadata). Accepts `Idempotency-Key` (Invariant #18); audited as
  `data_export`.
- **FR-5 — On-demand import/restore:** `POST /api/agents/{name}/data/import`
  (owner/admin) restores an uploaded tar into `/home/developer/data` via the
  existing agent-server `POST /api/agent-server/restore` primitive, whose
  `restore_from_tar` enforces the `data/**` allowlist and rejects absolute / `..`
  traversal. Audited as `data_import`.
- **FR-6 — Concurrency:** export and import are serialized per agent by a Redis
  operation lock (409 on contention).
- **FR-7 — Portability (MCP):** `export_agent_data` / `import_agent_data` MCP tools
  expose the capability so "move an agent" = template URL + `.credentials.enc` +
  data tar.

**Non-functional:** export never loads the full dataset into memory (stream →
temp → stream); the temp file is removed after the response is sent
(`BackgroundTask`). System agents are out of scope (no public/shared volumes;
`.trinity` is reset on their reset path).

**Out of scope (PR2 / follow-ups):** scheduled background snapshots,
`~/.trinity/pre-snapshot` SQLite-quiesce hook (`sqlite3 .backup` staging copy to
eliminate the hook-vs-tar race), snapshot retention, and the rename/purge
snapshot-dir cascade — all deferred to PR2. The pre-existing
home/public/shared **volume leak-on-purge** + **strand-on-rename** is a separate
fleet-wide bug filed independently.

## 42. Agent Plugin Manifest — declared, committed, self-healing (#1704)

### 42.1 Reframe — the real gap is git-reconstitution, not recreate

Claude Code records installed marketplace plugins in `~/.claude.json` (identity)
and copies each plugin's files into `~/.claude/plugins/cache/…` (the cache).
Both are gitignored — `.claude.json` correctly (session state + secrets),
`.claude/plugins/` by #1705 (repo bloat, the #1596 class). The literal issue
premise ("a container recreate loses plugins") is **not reproducible**: HOME
(`/home/developer`) IS the durable `agent-{name}-workspace` volume, no recreate
path removes it, and startup.sh preserves untracked files — so a plain recreate
keeps both manifest and cache. The genuinely-unprotected surface is a **git-based
reconstitution** into a fresh/empty volume or a **new host** (the #1169
"move an agent" model exports `data/` only; the #834/#1581 hard-purge removes the
volume), where the gitignored files are exactly what a clone drops. #1705 removed
the last incidental crutch (the cache used to be auto-committed, so a fresh clone
accidentally restored plugins), so on that path plugin loss is now complete.

The mechanism is therefore: make the plugin selection a **first-class, declared,
committed, secret-free, self-healing** piece of agent config — which also
trivially covers recreate/reset/move. This is the **agent-local half** of the
incubating global plugin-management model (trinity-enterprise#192): the same
normalized shape a future per-agent assignment surface materializes, reconciled
on start. This PR ships the **template-declared** half; capturing plugins
installed at **runtime** (a distill of Claude's own settings) is a deferred
follow-up (fragile, couples to Claude's moving internal files, may be subsumed by
#192).

### 42.2 Functional requirements

- **FR-1 — Declaration:** a template may declare a `plugins:` block in
  `template.yaml`:
  ```yaml
  plugins:
    marketplaces:
      - name: abilityai
        source: abilityai/abilities        # owner/repo shorthand or an https:// URL
    installed:
      - trinity@abilityai                    # plugin@marketplace
    # enabledPlugins: { trinity@abilityai: true }   # Claude settings.json shape, also accepted
  ```
  The reader (`services/template_plugins.py`) is **total** — never raises,
  degrades to named errors — mirroring the ent#89 `schedules:` reader; both
  catalog builders surface normalized `plugins` + `plugin_errors`. Opt-in: an
  absent/empty block is a full no-op.
- **FR-2 — Materialization:** at creation the backend writes a nested
  `~/.trinity/plugins.yaml` (`git_service.materialize_plugins`, the shared
  injection-safe heredoc writer, `sort_keys=True`) from a `_TemplateResolution.
  declared_plugins` carrier fed by all three resolver branches (github source
  metadata, local `template_data`, copy snapshot). Ghost-skipped and non-fatal
  (sits inside the creation rollback fence). **Deterministic** — a stable set
  produces a byte-identical file, so the 15-min auto-sync loop never re-commits a
  churning manifest.
- **FR-3 — Committed (the portability divergence):** `.trinity/plugins.yaml` is
  in `_TRINITY_AUTHORED_PATHS`, so it rides the #2070 contents-only `!`
  re-include AND the `git rm --cached` exemption — it is COMMITTED (unlike the
  volume-local `persistent-state.yaml` / `data-paths.yaml`), which is what lets it
  survive a git-based reconstitution. `.claude.json` and `.claude/plugins/` stay
  gitignored (#1705 intact — the manifest is a distilled, plugin-only,
  secret-free declaration, never the cache or the raw manifest).
- **FR-4 — Self-heal at boot:** startup.sh runs
  `python3 -m agent_server.plugins_reinstall` (after credential injection — a
  private marketplace needs a git credential at install time, resolved from the
  agent's `GITHUB_PAT` env, never the manifest). It reads current state via
  `claude plugin [marketplace] list --json`, adds missing marketplaces
  (`marketplace add`) and installs missing plugins (`install`, with `--yes`
  passed only when the CLI's `--help` advertises it — #2305), and runs
  **zero** subprocesses when the declared set is already present (volume-persisting
  restart). Non-fatal; each action logged (`installed`/`skipped`/`withheld:<reason>`).

### 42.3 Security

- The `plugins.yaml` on the agent-writable volume is **untrusted**: parsed with
  the ent#314 hardened loader (size cap + `AliasPolicy.REJECT`) on the agent side
  too, and every marketplace/plugin name AND the marketplace `source` are
  charset-validated at both the backend boundary and the boot hook.
- The marketplace `source` is the dangerous argument (it points where
  `marketplace add` fetches from): it must be `owner/repo` or an `https://` URL
  with **no `user:token@` userinfo** (refused, run through `redact_url_userinfo`),
  no traversal, no leading `-` (argument injection). Names/sources are passed as
  subprocess **arg lists**, never a shell string; every call is `timeout`-bounded
  with `stdin=DEVNULL` so a no-TTY prompt cannot hang.

### 42.4 Honest scope / known limitations

- **Runtime-install distill deferred** — plugins installed after creation
  (runtime `/plugin install`, not in the template) are not captured yet; that
  needs an agent-side distill of Claude's own `known_marketplaces.json` +
  `enabledPlugins`, whose shapes are undocumented and version-drifting.
- **Cornelius / tokenless source-mode agents** cannot push a materialized
  `.trinity/plugins.yaml` back to git, so the boot hook **falls back to reading
  the `template.yaml plugins:` block** the re-cloned template carries (same
  nested shape; BUDGET alias policy since template.yaml may legitimately anchor).
  startup.sh's guard fires on the manifest OR a top-level `plugins:` key, so the
  fallback is reachable; their plugins otherwise survive by volume + boot re-install.
- **Supply chain:** `plugin@marketplace` pins identity, not a commit — a
  re-install re-fetches the marketplace's current content (the #192
  `auto_update: on` behaviour); a pinned mode is a documented follow-up.

### 42.5 Platform-provided plugin set — deploy-as-is, onboard-in-place (ent#411)

- **Status**: ✅ Implemented (2026-08-18)
- **Problem**: §42 reads the plugin set from a declaration, which is chicken-and-egg
  for the agent that most needs it. A bare `github:owner/repo` with no
  `template.yaml` declares nothing → nothing installs → `trinity@abilityai`, whose
  `/trinity:onboard` would *write* that `template.yaml`, is absent. The only escape
  was a prose instruction telling the agent to run the CLI itself — the
  prose-dispatch anti-pattern the playbook-call rule exists to remove. `create_agent`
  already tolerates a missing `template.yaml`, so *deploy-as-is* worked and only
  *onboard-in-place* was blocked.
- **Pre-install**: `docker/base-image/Dockerfile` registers the `abilityai`
  marketplace and installs `trinity@abilityai` at build (`ARG
  TRINITY_PREINSTALL_PLUGINS=1`). Never fatal — an unreachable marketplace at build
  time logs and the image still builds, because the boot hook is the reconciler.
  Docker populates an empty named volume from the image on first mount, so a NEW
  agent inherits the pre-install and boots with **zero subprocesses**; an agent whose
  volume predates the image self-heals through the hook instead.
- **Ensured every boot**: `plugins_reinstall.merge_platform_defaults` unions the
  platform set into whatever is declared, so an undeclared agent still gets it
  (`status: platform_defaults_only`).
- **Additive, never subtractive**: a `plugins:` block that omits `trinity@abilityai`
  does not uninstall it. Nothing in this module ever uninstalls anything — reconcile
  means "install what is missing", not "make the set match".
- **The platform marketplace name is pinned to its source**: the manifest is on the
  agent-writable volume, so a declaration that re-points `abilityai` at another repo
  is ignored (with a log). A redefinable platform marketplace would turn a
  self-healing boot step into an arbitrary-code-fetch primitive.
- **Operator opt-out**: `TRINITY_PLATFORM_PLUGINS=0` at runtime (status stays
  `no_manifest`, distinct from a failure) and `--build-arg TRINITY_PREINSTALL_PLUGINS=0`
  for an air-gapped build.
- **Honest status**: each reconcile is recorded to `~/.trinity/plugins-state.json`
  (`status`, `platform_defaults_enabled`, installed / skipped / withheld-with-reason),
  surfaced by compatibility check **I-006** (INFO). "The marketplace was unreachable"
  and "the operator never wanted it" are different facts, and a bare presence flag
  cannot separate them. The file is agent-writable, so I-006 cross-checks the claim
  against the recorded lists rather than trusting a free-text status, and a missing
  file is a SKIP (image/boot predates the mechanism), not a failure.
- **Ordering caveat**: an agent on a base image built before this change lacks the
  pre-install and pays one install at next boot — the same caveat as #1704's hook.
- **Out of scope here** (owned by the marketplace, `abilityai/abilities`):
  `/trinity:onboard`'s in-place mode itself — detect-in-container, write the files,
  push back or emit a patch, verify via `get_agent_compatibility_report`.
- **Guide**: `docs/TRINITY_COMPATIBLE_AGENT_GUIDE.md` → "Deploy as-is, then onboard
  in place".
