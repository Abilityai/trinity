# Requirements — GitHub Integration

> Part of Trinity's requirements set. Index & write-path rule: [requirements.md](../requirements.md).

---

## 11. GitHub Integration

### 11.1 GitHub Sync
- **Status**: ✅ Implemented (2025-11-29, Updated 2026-02-28)
- **Description**: Two sync modes - Source (pull-only, default) and Working Branch (bidirectional)
- **Key Features**: Pull button, sync button, content folder gitignored, branch selection via URL syntax or parameter
- **Branch Selection** (GIT-002): URL syntax `github:owner/repo@branch` or explicit `source_branch` parameter in MCP create_agent tool
- **Flow**: `docs/memory/feature-flows/github-sync.md`

### 11.2 GitHub Repository Initialization
- **Status**: ✅ Implemented
- **Description**: Initialize GitHub sync for existing agents
- **Repo root (#2938)**: a repository that does not exist yet is always created at `/home/developer` — the one root the agent server's git router reads — whatever `workspace/` holds; an existing repo (a legacy workspace-rooted one included) stays where `git rev-parse --show-toplevel` finds it — and because the agent server reads only `/home/developer`, the post-init verify then refuses a workspace-rooted one with a 400 and rolls the config back (before #2938 that case returned 200 and reported "not enabled" forever). The pre-#2075 "populated `workspace/` ⇒ legacy root" content heuristic is retired: it created a template's repo where Sync / Log / the git panel could never see it.
- **Verified where it is consumed (#2938)**: init is confirmed through the agent server's own `GET /api/git/status` after the backend's `git rev-parse --git-dir`; `git_enabled: false` there fails the init with a named reason (400, config row rolled back), an unanswerable probe warns and keeps the backend verdict. A backend-only check cannot catch a mis-rooted repo, since it runs in the directory the backend chose.
- **Flow**: `docs/memory/feature-flows/github-repo-initialization.md`

### 11.3 Operator-Readable Conflict Diagnosis (S5)
- **Status**: ✅ Implemented (2026-04-19)
- **Description**: Replace the raw git stderr that previously leaked into `GitConflictModal` with structured classification and per-class operator copy so non-developers can understand what failed and what to do.
- **Key Features**:
  - `ConflictClass` enum (7 members: `AHEAD_ONLY`, `BEHIND_ONLY`, `PARALLEL_HISTORY`, `UNCOMMITTED_LOCAL`, `AUTH_FAILURE`, `WORKING_BRANCH_EXTERNAL_WRITE`, `UNKNOWN`) + pure `classify_conflict()` in both backend (`git_service.py`) and agent-server (`utils/git_conflict.py`) — the two runtimes don't share code.
  - 409 responses now carry `conflict_class` in body and an `X-Conflict-Class` header alongside the legacy `X-Conflict-Type`.
  - Frontend `COPY` lookup in `GitConflictModal.vue` renders per-class title/body/recommendation; raw git stderr lives inside an expandable `<details>` element.
  - Pre-S5 fallback preserved for older agent images that don't emit `conflict_class`.
- **GitHub Issue**: #386 (Epic #381)

### 11.4 Parallel-History Detection (S2)
- **Status**: ✅ Implemented (2026-04-19)
- **Description**: When the agent's working branch and the upstream pull-branch share no recent ancestor and both have diverging commits, render a different conflict modal that offers an "Adopt latest upstream (preserve my state)" recovery instead of the (always-wrong) Pull-First / Force-Push pair.
- **Key Features**:
  - `/api/git/status` returns `common_ancestor_sha`, `common_ancestor_age_days`, and `pull_branch` (label-agnostic copy).
  - Frontend `isParallelHistory` predicate: `(no common ancestor OR ancestor age ≥ 30 days) AND behind > 0`.
  - New sibling modal variant in `GitConflictModal.vue`; existing pull/push variants untouched.
  - Primary recovery button calls the S3 endpoint owned by #384 (deferred dependency).
- **GitHub Issue**: #385 (Epic #381)
- **Flow**: `docs/memory/feature-flows/github-sync.md`

### 11.5 Branch Ownership Enforcement (S7)
- **Status**: ✅ Implemented (2026-04-19)
- **Description**: Prevent silent data loss from two agents binding to the same `(github_repo, working_branch)` pair (2026-04-17 alpaca incident).
- **Key Features**:
  - Layer 0/1: single `reserve_and_generate_instance_id` helper atomically generates a UUID, probes `git ls-remote`, and inserts under the partial UNIQUE; retries 5x on collision.
  - Layer 2: partial UNIQUE `(github_repo, working_branch) WHERE source_mode = 0` on `agent_git_config`; migration refuses to install on existing duplicates so operators rebind first.
  - Layer 3: agent-server pushes with `git push --force-with-lease=<branch>:<expected-sha>`; lease rejection returns 409 + `X-Conflict-Type: branch_ownership_collision` and emits a structured alert into `~/.trinity/operator-queue.json` so the Operating Room surfaces the collision.
- **GitHub Issue**: #382 (Epic #381)
- **Flows**: `docs/memory/feature-flows/github-repo-initialization.md`, `docs/memory/feature-flows/github-sync.md`

### 11.6 Persistent-State Allowlist (S4)
- **Status**: ✅ Implemented (2026-04-19)
- **GitHub Issue**: #383 (primitive); consumer #384 (S3 reset-preserve-state, pending)
- **Description**: Named allowlist of workspace paths that must survive a template-level reset. Materialized to `.trinity/persistent-state.yaml` at agent creation so runtime sync/reset paths don't depend on the 10-minute `template.yaml` cache. Operator-editable per-agent.
- **Key Features**: Default five-pattern list (`workspace/**`, `.trinity/**`, `.mcp.json`, `.claude.json`, `.claude/.credentials.json`); per-template override via `persistent_state:` key; readers on backend and agent-server with default fallback
- **Scope**: Primitive only — the reset-preserve-state operation that consumes it lands in #384
- **Flow**: `docs/memory/feature-flows/persistent-state-allowlist.md`

### 11.7 Reset-to-Main-Preserve-State (S3, #384)
- **Status**: ✅ Implemented (2026-04-18)
- **Description**: First-class UI-accessible recovery path for the parallel-history deadlock — hard-reset the agent's working branch to `origin/main` while preserving files listed in the persistent-state allowlist (#383 / S4)
- **Key Features**: Pre-destructive backup to `.trinity/backup/<iso-ts>/`, `git push --force-with-lease`, three 409 guardrails (`agent_busy`, `no_git_config`, `no_remote_main`), owner-only auth, integration with S4's `_read_persistent_state()` reader
- **Endpoint**: `POST /api/agents/{name}/git/reset-to-main-preserve-state`
- **Flow**: `docs/memory/feature-flows/github-sync.md` (Recovery section)

### 11.8 Git Sync Health Observability (#389, #390)
- **Status**: ✅ Implemented (2026-04-19)
- **Description**: Per-agent sync-state tracking, 15-min auto-sync heartbeat, dashboard health dot, operator-queue alerts on consecutive failures, and a fleet-wide audit endpoint with duplicate-binding detection. Fixes P1 (silent desync) and P6 (working-branch divergence hidden) from the git-improvements proposal.
- **Key Features**:
  - `agent_sync_state` table + `auto_sync_enabled` / `freeze_schedules_if_sync_failing` flags on `agent_git_config`
  - 15-min `GIT_SYNC_AUTO` heartbeat loop in the agent container (default-on for non-source-mode GitHub-template agents)
  - Dual `ahead_main`/`ahead_working` tuples in `GET /api/git/status` (P6 fix)
  - `SyncHealthService` emits `sync_failing` operator-queue entries at `consecutive_failures ≥ 3` (leader-leased across uvicorn workers, #2742 — `synchealth:leader`, fail-open. Note the counter is per *poll*, not per worker, so one leader instead of two **doubles** time-to-`sync_failing` from ~90 s to ~180 s; cadence knob `SYNC_HEALTH_POLL_INTERVAL_SECONDS`, default unchanged at 60 s)
  - `GET /api/agents/sync-health` (batch) + dashboard dot
  - `GET /api/fleet/sync-audit` with `duplicate_binding` flag (§P5 query)
  - **Amended by §11.19 (trinity-enterprise#706):** health measures whether the agent and its repository *agree*, not only whether the last push succeeded. The state (green / yellow / red / unknown), its reason and the thresholds are computed by the backend from one policy module and served to every surface; `utils/syncHealth.js` no longer owns a threshold. The schedule freeze keys on divergence age for work agents as well as on `sync_failing`.
- **Flow**: `docs/memory/feature-flows/git-sync-health.md`
- **Upstream**: Epic #381 — sub-issues #389 (S1), #390 (S6)

### 11.9 Survivable Git Maintenance — platform-owned repo upkeep (#1595, extends #1596)
- **Status**: ✅ Implemented (2026-07-14)
- **Description**: Git's own auto-gc can never complete inside an agent container (a detached `gc --auto` reparents to PID 1 and the #817 orphan sweep SIGKILLs it — silent unbounded `.git` bloat; 44 GB / 97%-garbage repos observed in production). The platform disables agent-side auto-gc and owns maintenance via a survivable, guarded pass in the auto-sync loop.
- **Maintenance-ownership contract**: the base image ships `gc.auto=0`, `gc.autoDetach=false`, `maintenance.auto=false`, `maintenance.autoDetach=false` (`/etc/gitconfig`; `git_service` setup mirrors them into `~/.gitconfig`); the auto-sync loop's maintenance pass is the **single owner** of `/home/developer/.git` upkeep, and runs on **every** tick whether auto-sync is on or off and whether the push succeeded (#4000). Named residuals: sub-repos cloned into the workspace get no maintenance (blind spot, same as pre-fix); maintenance bounds *garbage*, not *history* — unbounded history growth stays with the deferred squash / geometric-repack follow-up.
- **Key Features**:
  - `agent_server/utils/registered_run.py` — the one seam for agent-server child subprocesses: orphan-sweep registration (`add_transient_pid`, call-time TTL) + process-group timeout kill (`start_new_session` + `killpg`)
  - Auto-sync cycle off the event loop (`asyncio.to_thread`) with a non-blocking repo lock; mutating git endpoints 409 `agent_busy` under contention
  - Trigger: packs ≥ `GIT_MAINTENANCE_PACK_THRESHOLD` (20) OR loose ≥ `GIT_MAINTENANCE_LOOSE_THRESHOLD` (6700); guards: free-disk preflight, exponential failure backoff (1h→24h), env-tunable budget (`GIT_MAINTENANCE_TIMEOUT_SECONDS`)
  - Concurrent-writer safety: `repack -A -d -l --unpack-unreachable=1.hour.ago` + `reflog expire --all` + `prune --expire=1.hour.ago` (never `--prune=now`; no `gc`, which would repack a second time unbounded — #4000); `pack.threads=1` + `pack.windowMemory=128m` RSS bound
  - Platform git children run with `-c maintenance.auto=false` (`registered_run.GIT_NO_AUTO_MAINTENANCE`), so a repo-local re-enable can never make a bounded platform `fetch`/`pull`/`commit`/`merge`/`rebase` start a repack that its timeout kills (#4001).
  - Stale-lock hygiene: startup reap (`index.lock`, `gc.pid`, `maintenance.lock`, ref/reflog locks) + per-cycle age-gated reap incl. abandoned `tmp_pack_*` and, since #4001, `objects/maintenance.lock`. **#2742 makes the startup reap speak** (it was `rm -f`, silent whether or not it removed anything): it now tests-then-removes, echoes a line naming each lock it cleared, and drops a marker the agent server converts into `sync_state.last_lock_recovery` → the `lock_recovery` field on `GET /api/git/status`, so a self-healed wedge reaches the platform instead of vanishing. It also now reaps `index.lock` under `<gitdir>/modules/*` and `<gitdir>/worktrees/*` — covered by nothing before, so a submodule or linked-worktree wedge survived every restart.
  - Signal: `pack_count`/`loose_objects`/`maintenance_failures` in sync-state → `agent_sync_state` (agent-supplied ints coerced at the boundary) → `GET /api/agents/sync-health`; edge-triggered `git_bloat` operator alerts (`GIT_DIR_ALERT_BYTES` default 10 GiB; 3 consecutive maintenance failures); `git_stats_at` → `agent_sync_state.git_stats_at`, and canary RD-04 (stats NULL or measured > 24 h ago on a running agent) / RD-05 (loose > 3×6700 or packs > 3×20, level-triggered) (#4000)
  - **Lock-free status read (#2742)**: `GET /api/git/status` — the surface the 60 s `SyncHealthService` poll drives — runs `git --no-optional-locks status --porcelain -z`, so the poll no longer takes `.git/index.lock` ~2×/min in every agent workspace (the flag is scoped to THIS one call site; the auto-sync commit path and the `sync`/`pull` bodies legitimately want the index writeback and keep the plain form). Every status child now routes through `run_registered`, so a sweep tick straddling the 30 s `git fetch` can no longer orphan ref litter. The handler is computed in ONE worker thread behind a loop-level single-flight, so concurrent callers (poller + UI git panel + MCP `get_git_status`) coalesce onto one computation and one `git fetch origin` — and the response carries `computed_at`, because coalescing is bounded staleness and a follower can be served a snapshot up to one leader-run old.
  - **Stuck-lock report, never a runtime delete (#2742)**: a currently-present `index.lock` is *observed* and surfaced as `index_lock_stuck`, never unlinked. A 0-byte lock is the signature of a **live** `git add` for ~100 % of its life (measured: 29 s at 60 000 files; 155 s under a `clean` filter), `st_mtime` is stamped at create and never advances, so neither size nor age separates *abandoned* from *busy* — and a wrong unlink promotes another git's in-flight file onto `.git/index`, a permanent 0-byte-index wedge that no Trinity path clears. Detection is therefore a **two-point inode-stability** observation (same `st_ino`/`st_mtime_ns`/`st_size` unchanged across ≥3 ticks spanning ≥15 min), which is also immune to a forward clock step; the tunable is the number of stable sightings, not a wall-clock age. The observer resolves the real gitdir (`.git` is a FILE for a worktree or submodule) and covers `<gitdir>/index.lock`, `<gitdir>/modules/*/index.lock` and `<gitdir>/worktrees/*/index.lock`. It takes no repo lock (an `lstat` needs none, and holding one would make a status poll a new source of 409 `agent_busy`) and is wrapped in its own `except OSError` — an observability path must never be able to 500 the feed it feeds.
- **Rollout**: base-image rebuild + agent recreate required; recovery of pre-existing bloated fleets is ops-side (trinity-ops-agent#127) using the tunable budget + memory bounds
- **Flow**: `docs/memory/feature-flows/git-sync-health.md`
- **Related**: #1505 (general sweep-subtree seam — evidence cross-filed), #1501 (transient-pid seam), #1596 (threshold repack, superseded parameters), #2742 (the sync-health poll no longer takes or orphans `index.lock`)

### 11.10 Per-User GitHub PAT (ent#162)
- **Status**: ✅ Implemented (v0.8.5 payload) — OSS-core half of a private feature.
- **Description**: A non-admin user can store **one personal GitHub token** in
  their own settings, so agents they create are no longer confined to the admin's
  global-PAT repo scope. It is a per-user, self-service credential — set/cleared
  only by its owner — that feeds the agent-**creation** git identity. Storage:
  a new credential-bearing column `users.github_pat_encrypted`.
- **FR-1 — Who can set it (self-service, owner-only)**: three endpoints on the
  caller's **own** account (`Depends(get_current_user)`; never another user's):
  - `GET /api/users/me/github-pat` → `{configured: bool, has_global: bool}` —
    **status only, the token is never returned** (see FR-5).
  - `PUT /api/users/me/github-pat` → validates the token against GitHub before
    storing (**honest validation**: GitHub-rejected → 400; GitHub-unreachable →
    503 — never "your token is bad" when we never got an answer), then encrypts
    at rest. Returns the resolved `github_username`, never the token.
  - `DELETE /api/users/me/github-pat` → clears it; agents already created under
    it keep their own persisted per-agent copy (#347) and are unaffected — only
    **future** creations fall back to the global PAT.
- **FR-2 — Three-tier resolution ladder (agent CREATE path)**:
  `settings_service.resolve_github_pat(agent_name, owner_id) -> (pat, tier)`
  resolves in strict order and returns the tier so the create path can key its
  persist decision:
  1. **`per_agent`** — the agent already has its own PAT (#347 explicit override).
  2. **`per_user`** — the **agent owner's** personal PAT, read **live** by
     `owner_id`. Resolution keys on **ownership only**, never on a calling/sharing
     user, so a sharee can never inject their PAT as the agent's git identity.
  3. **`global`** — the admin-set / env global PAT.
  4. **`none`** — nothing configured (`pat == ""`).
- **FR-3 — Persist carve-out (which tiers become the per-agent PAT)**: at
  creation the resolved value is persisted as the agent's #347 per-agent PAT for
  **`per_agent`/`per_user`** — **but NEVER for `global`**. A global-fallback agent
  deliberately keeps `github_pat_encrypted` **NULL** so
  `github_pat_propagation_service` continues to reach it when an admin rotates the
  global PAT (ent#162 Decision 2). Persisting the global value there would sever
  that propagation and freeze the agent on a stale token.
- **FR-4 — Recreate/restart ladder is 2-tier, never re-derives per-user**: the
  env-rebuild path on recreate/restart uses
  `settings_service.get_github_pat_for_agent(agent_name)` = **per-agent → global
  only**. It deliberately does **not** consult the per-user tier: re-deriving a
  live per-user PAT there would make `check_github_pat_env_matches` reactive, so
  **adding or rotating a personal token in Settings would force-recreate the
  owner's running agents and kill in-flight work.** The per-user tier is a
  **create-time input only**; adding a personal token never disturbs a running
  agent.
- **FR-5 — Never echoed on read (requirement, not just current behavior)**: no
  read path returns the stored token. `GET /me/github-pat` returns a `configured`
  flag; `PUT` returns the derived `github_username`. This is a standing
  requirement — a future field/endpoint MUST NOT surface the plaintext PAT.
- **FR-6 — Encryption at rest (Invariant #12)**: `users.github_pat_encrypted` is
  an **AES-256-GCM JSON envelope** via `services/credential_encryption.py`;
  plaintext persistence is forbidden. The column is listed among the tables under
  Invariant #12 in `architecture.md` (channel/subscription/PAT credential tables).
  Resolved live by the owner at agent creation; see §Security cross-reference in
  `security.md` §20.9.
- **Source of truth**: resolver `services/settings_service.py`
  (`resolve_github_pat` create-path, `get_github_pat_for_agent` recreate-path);
  column + envelope `db/schema.py` / `db/tables.py` /
  `services/credential_encryption.py`; endpoints `routers/users.py`. Prose it
  supersedes: the `users` table block in `architecture.md`.

### 11.11 PAT-Free Clone of Public Templates (trinity-enterprise#123)
- **Status**: ✅ Implemented (2026-07-23) — gating prerequisite for the ent#122
  fresh-install fleet provisioning epic (first-run manifest seed ent#124, UI
  manifest install ent#126).
- **Description**: Creating an agent from a **public** `github:owner/repo`
  template with **no** GitHub PAT anywhere (no per-agent, per-user, or global
  token) succeeds via an **anonymous, read-only, source-mode clone**. Previously
  the create path hard-failed 400 without a token and `startup.sh` skipped the
  clone entirely when `GITHUB_PAT` was empty.
- **FR-1 — Tokenless create is source-mode only**: a tokenless request with
  `source_mode` falsy (explicit `False` **or** `None`) fails with a named 400
  ("bidirectional git sync requires write credentials") — working-branch mode
  pushes at boot and is impossible anonymously. Fork-to-own requests are
  unaffected (they carry the user's PAT).
- **FR-2 — Visibility probe rides the git transport, not the REST API**:
  the tokenless path validates reachability via a credential-less
  `git ls-remote <url> HEAD` (`git_service.probe_anonymous_repo_access`) — the
  same transport the container clone uses, immune to the anonymous REST 60/hr
  cap. Outcomes: reachable → proceed; definitive auth-challenge/not-found →
  named 400 *"not found or private — add a GitHub token"* (anonymous GitHub
  cannot distinguish the two; no new existence oracle); transient failure →
  **fail-closed 502** (same transport ⇒ the clone would fail too; avoids a
  silently-empty agent while monitoring is default-off). PAT-ful validation
  is unchanged (REST probe, GitHubError → 502).
- **FR-3 — Container env carries no token vars**: `GITHUB_PAT`/`GH_TOKEN`/
  `GITHUB_TOKEN` are set only when a PAT exists; `GITHUB_REPO` +
  `GIT_SYNC_ENABLED` + `GIT_SOURCE_MODE` are set for every github-template
  agent. Applies to creation (`_apply_github_env`) AND the rebuild-recovery
  seam (`lifecycle._apply_persisted_auth_env`) so a tokenless agent rebuilt
  after container loss still clones (silent-empty-agent class, #843/#1439).
- **FR-4 — startup.sh clones anonymously**: clone gate is `GITHUB_REPO`-only;
  `CLONE_URL` is the **credential-less** form for every agent (ent#615 — see
  §11.16; the PAT-bearing branch is gone, and the credential arrives per
  operation from the `trinity` git credential helper); tokenless
  git network ops run with `GIT_TERMINAL_PROMPT=0` (deterministic fail-fast);
  on restart the baked-env PAT falls back to the workspace `.env` value
  before the origin URL is rewritten (preserves a live-injected per-agent PAT
  across ops-path raw restarts, #1264/#1089), and the rewrite itself is
  **conditional** — it never strips userinfo it has not already replaced.
  Tokenless agents get a
  **blackholed push remote** (self-describing invalid push URL) so any
  in-container `git push` fails legibly; the gate is "a credential resolves",
  which for an ent#123 agent is still false.
- **FR-5 — Push surfaces fail honestly**: backend push paths (`sync_to_github`,
  `reset_to_main_preserve_state`) pre-check write credentials — baked env
  `GITHUB_PAT` **or** the per-agent PAT row **or** (ent#615) anything the
  `trinity` credential helper resolves in the container, asked by exit code
  and only for an agent the first two tiers call tokenless. The parenthetical
  that used to stand here — "never the global tier, which cannot reach a
  tokenless container" — was made FALSE by ent#615: a global PAT the helper
  resolves does reach the remote, and answering `no_write_credentials` to an
  agent that can push is a lie. Returns conflict_type
  `no_write_credentials` with the actionable message. MCP `git_sync` suppresses
  the "resolve via chat" hint for this conflict type.
  **Amended by §11.12 (ent#109):** the message no longer teaches the manual
  workaround ("create a new agent with fork-to-own + data import"). It now points
  at **Bind to your own repo** in *this* agent's Git tab — the in-place retrofit
  that keeps the accumulated workspace — or at adding a GitHub token. Both
  surfaces change together (Invariant #13): `git_service.NO_WRITE_CREDENTIALS_MESSAGE`
  and the MCP `git.ts` 409 hint.
- **FR-6 — Private repos with no token fail with a named error**, never a raw
  500 (FR-2's combined 400 at create; auth-classified clone failure +
  `.git-clone-status` marker in-container if a repo goes private later).
- **FR-7 — A public template's metadata read does not depend on one tier's
  token (#3725)**: the create-path `template.yaml` read keeps today's single
  read with the preferred tier when it answers (200, or a clean 404 = absent).
  When that read is unreadable it walks the remaining tiers in resolver order
  (per_user → global, each token value once — `resolve_github_pat_candidates`),
  where only a 200 ends the walk; then the credential-free path: an anonymous
  `git ls-remote` proves the repo public and pins the ref to a SHA
  (`probe_anonymous_ref`), and `raw.githubusercontent.com/{owner}/{repo}/{sha}/template.yaml`
  is read through the hardened loader — a 404 there is definitive absence and
  clears the earlier rejections. Skipped (fail-closed) on a non-default
  `TRINITY_GIT_BASE_URL`. Only an HTTP 401 replaces the create's identity (with
  the tier that read, or tokenless — re-gated by FR-1, naming the rejected
  saved token); never persisted, never on fork, never on 403 or an outage. A
  403 from the REST access check is re-checked over the git transport with the
  same token against the branch to clone (`probe_tokened_repo_access`). When no
  path can read, the refusal stays 503 `TEMPLATE_METADATA_UNAVAILABLE` and
  names every tier tried with a status category (`detail.attempts`), never a
  token or URL. The ent#14 fail-closed gate is unchanged for a template no
  path can read.
- **Mixed-fleet caveat (release note)**: an un-rebuilt base image still has the
  old `GITHUB_PAT`-gated clone block — tokenless creation on an old image
  yields an empty agent with no failure marker. Base-image rebuild is a hard
  ordering requirement when upgrading.
- **Source of truth**: `services/agent_service/crud.py`
  (`_resolve_github_repo_and_pat`, `_validate_github_access`,
  `_apply_github_env`), `services/agent_service/lifecycle.py`
  (`_apply_persisted_auth_env`), `services/git_service.py`
  (`probe_anonymous_repo_access`, write-credential guard),
  `docker/base-image/startup.sh`.
- **GitHub Issue**: trinity-enterprise#123 (Epic ent#122)

---

### 11.12 Post-Creation Repo Binding — "Bind to your own repo" (trinity-enterprise#109)

- **Status**: ✅ Implemented (2026-08-02) — the last gate in the ent#122
  fresh-install fleet-provisioning flow; supersedes ent#230.
- **Description**: Point a **live** agent at a GitHub repo the **user** owns,
  creating the repo if needed, from the agent's *current workspace* — not from
  the template. Closes the ownership retrofit that §11.11 opened: a tokenless
  public-template agent (ent#123, e.g. the default Cornelius) accumulates a
  knowledge base it cannot push anywhere, and the only previously documented
  escape was "create a new agent with fork-to-own and import your data", which
  discards the agent's identity, name reservation, and history.
- **Framing**: this is a **rebind**, not a fork verb. The operation is *"point
  this agent at a GitHub repo you own."* An agent that already has a writable
  repo is therefore an ordinary rebind (typo'd destination, wrong PAT account,
  org migration, partial-failure retry), not a refusal — which is what makes
  ent#109 AC #3 ("works for any agent") literally true.
- **Endpoint**: `POST /api/agents/{name}/git/bind-to-own-repo` (+
  `GET /api/agents/{name}/git/bind-to-own-repo/status` so a client that eats a
  proxy timeout can resolve the outcome). Orchestration lives in
  `services/agent_service/repo_binding.py` (Invariant #1); the router is a thin
  HTTP mapper over domain errors.
- **The token (#3164).** `github_pat` is optional on both fork-to-own (`ForkToOwnRequest`) and the repo binding (`BindAgentRepoRequest`); a supplied token wins. Omitted, the write identity is the user's **saved personal** GitHub token (Settings → MCP Keys → Personal GitHub Token): at create the resolver's `per_user` tier (`crud._apply_fork_to_own`), and only from a signed-in session, because the fork makes it the new agent's token (a credential bind, INTERACTIVE; any key is the named 400 `FORK_PAT_REQUIRED`, trinity-enterprise#719), at bind the caller's own row read by user id (`db.get_user_github_pat` — never the agent's current per-agent token). It is persisted as the agent's per-agent PAT with tier `fork` exactly as a typed one. The **platform/global token is never a fork or bind identity**: with no personal token the request is a named 400 `FORK_PAT_REQUIRED` pointing at Settings — the destination would otherwise belong to the platform account, and the per-agent row would bake in the global PAT (ent#162 Decision 2). A token refusal raised while using the saved token says so (`token_source: "saved"`, message naming Settings). The UI reads presence only (`GET /api/users/me/github-pat` → `configured`) and shows "Using your saved GitHub token" with an explicit "Use a different token" override (`SavedGithubTokenField.vue`).

- **FR-1 — Supported row states are an explicit table; the unclassified is
  refused by name, never guessed.** Partitioned by `source_mode`, which is the
  column `idx_git_config_repo_branch_unique` actually keys on
  (`WHERE source_mode = 0`) — *not* by write-credential state, which is an
  orthogonal column and would mis-route:

  | Row state | Handling |
  |---|---|
  | No `agent_git_config` row (`local:` template agent) | 400 `BIND_NO_GIT_CONFIG`, pointing at Initialize GitHub Sync. Deferred; see the State-A note below. |
  | Row, `source_mode = 1`, any credential state | **Supported — the main path.** Includes tokenless (Cornelius) *and* already-writable ent#93 fork agents. |
  | Row, `source_mode = 0` (carved `trinity/<agent>/<id>` working branch) | 409 `BIND_WORKING_BRANCH_MODE_UNSUPPORTED` — rebinding moves the row *within* the partial unique index and needs a branch re-reservation. Out of scope explicitly. |
  | Row present, container has no `.git`, or the live `origin` disagrees with the row | 409 `BIND_STATE_UNCLASSIFIED`, reporting **both** observed values. |
  | `is_system` agent (`trinity-system`) | Refused by the existing `BIND_NO_GIT_CONFIG` path — it is provisioned from a bundled template and has no git-config row, so it never reaches the container recreate. Asserted by test, not inferred. |

  Every refusal is **structural** ("this shape needs machinery this feature does
  not build"), not product gating, and each names the state and the next action.

  **Resumption exception.** When the row *already names the requested
  destination*, the operation is a retry of a partially-applied bind and the
  last two refusals do not apply: `origin` is allowed to lag the row, and
  branches already in the destination are the agent's own pushed history. Both
  are safe — `origin` never selects what is pushed (step 4 pushes by explicit
  URL and writes `origin` afterwards), and the push carries no `--force`/`+`
  refspec so unrelated history is rejected non-fast-forward. Without this,
  every post-commit failure message promises a retry that returns 409.

- **FR-8 — A GitHub PAT must be header-safe before it leaves the model.**
  A PAT is sent as `Authorization: Bearer <pat>` and embedded in a git remote
  URL; h11 rejects an illegal header value by **echoing** it, so a token
  carrying `\r`/`\n` — what a paste from a terminal or clipboard routinely
  produces — puts the raw credential in an error response and the
  Vector-captured platform log. `models._validate_pat_secret` strips surrounding
  whitespace (the common case must keep working) and rejects anything outside
  printable ASCII, for **both** `BindAgentRepoRequest` and `ForkToOwnRequest`.
  Because Pydantic v2 records the rejected value in `errors()["input"]` and
  FastAPI returns `exc.errors()` verbatim, `error_handlers.validation_error_without_input`
  strips `input` from every 422 entry — otherwise the guard would relocate the
  leak rather than close it.
  No refusal is reachable for the flagship tokenless agent or for a user
  re-running the operation after a typo or a partial failure.

- **FR-2 — `source_mode` is preserved at `1`; no branch reservation.** A rebind
  does **not** flip to working-branch mode. `source_mode` means *"track the
  source branch instead of carving `trinity/<agent>/<id>`"* — **not** read-only:
  ent#93's own fork-to-own agents are source-mode and still auto-push. Keeping
  it at `1` means the user's default branch holds their captures, `working_branch`
  is untouched, and no `reserve_and_generate_instance_id` call is needed. That the
  row also stays outside the partial unique index is a *fact about the index*,
  not the safety argument — FR-3 supplies the actual safety.

- **FR-3 — Concurrency: destination-scoped lock + a real CAS + a compensating
  restore.** The collision this feature can produce is *two different agents
  binding one destination repo*, so:
  - **`agent:bind_dest:{sha256(lower(destination))}`** — the lock that actually
    serializes the collision. SETNX + TTL, and **fail-closed (503 +
    `Retry-After`)**: a lost lock here means two repo creates, two DB writes,
    and two concurrent recreates of one container, so the export/import lock's
    fail-open calibration does not transfer.
  - **`agent:bind_op:{name}`** — agent-scoped, guards double-submit on one agent.
  - **CAS**: `db.rebind_git_config()` is a single
    `UPDATE agent_git_config SET github_repo=:new, source_branch=:default,
    auto_sync_enabled=1 WHERE agent_name=:a AND github_repo=:expected_old`.
    rowcount 0 ⇒ 409 `BIND_CONCURRENT_MODIFICATION` with **nothing partial
    written**. The predicate is named in the function's docstring.
  - **Loser path is a compensating `UPDATE` restoring the captured previous
    values — never `delete_git_config`.** On a *pre-existing* row a delete is
    destruction, not rollback: it strips a live agent's binding, so the next
    recreate drops `GITHUB_REPO` (the silently-empty-agent class, #843/#1439).
  - The ent#93 post-write re-check against
    `get_git_config_agent_names_for_repo` is kept as a **belt** (409
    `BIND_DESTINATION_IN_USE`), not as the mechanism.

- **FR-4 — The PAT is persisted LAST, after the container owns the new repo.**
  Ordering: classify → create/inspect destination → capture previous values →
  **CAS commit point** → in-container push + origin rewire → `set_agent_github_pat`
  → recreate → verify + audit. The in-container push uses the *request's* PAT
  directly and never needs the persisted row, so writing the credential early
  buys nothing and costs correctness: `_agent_has_write_credentials` reads the
  per-agent PAT row, so an early write makes the agent look already-writable on
  a retry and makes a mid-window manual push succeed against the **old** repo
  with the **new** token. A failure before the PAT write leaves the agent exactly
  as not-writable as it was, and the retry is clean.

- **FR-5 — A container recreate is mandatory; a DB-only rebind is silently
  reverted.** `docker/base-image/startup.sh`'s "repository already exists"
  branch rewrites `git remote set-url origin` **unconditionally** from the baked
  `GITHUB_REPO`, and the workspace-`.env` fallback covers `GITHUB_PAT` only —
  there is no `GITHUB_REPO` fallback. So the operation ends in
  `recreate_container_with_updated_config()`, which re-bakes the git env from
  the DB via `_apply_git_env_from_db` (`pat_gate="per_agent_only"`; this is why
  FR-4's PAT write must precede the recreate — the gate reads the per-agent PAT
  row). **A recreate is not a re-provision**: the same volumes are reused via the
  `volume_base_name` pin (#1664), and `agent_ownership` plus the 180-day name
  reservation are untouched (ent#109 AC #7). Consequently the S4 persistent-state
  allowlist (AC #2) is preserved **by construction** — the workspace volume is
  never detached and no snapshot/overlay step is required.

- **FR-6 — Owner-only *and* human-only, with explicit PAT disclosure.**
  `OwnedAgentByName` (uniform 404 for unknown *and* inaccessible, Invariant #8)
  **plus** `reject_agent_principal`. A role gate alone is insufficient: an
  agent-scoped key resolves to its owner *carrying the owner's role*, so on a
  default admin-owned install any agent's injected `TRINITY_MCP_API_KEY` would
  satisfy it (the trinity-ops-agent#232 trap; #1644/#1816 precedent). Blast
  radius is operator-scale — it creates external GitHub state, persists a
  credential, and replaces the container. The PAT is `SecretStr`, unwrapped once
  at the service boundary, persisted AES-256-GCM (Invariant #12), and **never**
  logged: every message crosses `scrub_secret(text, user_pat)` **and**
  `redact_url_userinfo` (git stderr can embed a *stale baked* token that is not
  `user_pat`). The UI carries the create-path disclosure verbatim — *the agent
  can read its own git credential, so prefer the narrow token*. **No MCP tool**:
  it would push a user PAT through the MCP layer.

- **FR-7 — The `no_write_credentials` surfaces point at this action.** Both
  surfaces change together (Invariant #13): `git_service.NO_WRITE_CREDENTIALS_MESSAGE`
  (consumed by `sync_to_github` and `reset_to_main_preserve_state`, mapped 409 in
  `routers/git.py`) and the MCP `git.ts` 409 hint. Neither teaches
  create-a-new-agent-and-import any more. The in-container blackhole sentinel in
  `startup.sh` is a third, agent-side surface that already reads correctly and is
  deliberately left unchanged.

- **Failure honesty**: a failure *after* the CAS commit point returns a
  structured 502 naming precisely what is saved (the row binding) and what is not
  (origin, PAT, env), and states that retrying converges — the destination
  inspect/create reuses the repo, and the push and rewire are idempotent. It does
  **not** claim self-healing: nothing re-drives the operation on its own.
  `BIND_RECREATE_FAILED` specifically instructs the operator to **start the agent
  through Trinity** to finish, because a *plain* container restart re-runs the
  `startup.sh` origin rewrite and reverts the rebind.

- **State-A note (`local:` template agents)**: deferred. On a fresh install that
  population is the three bundled demo agents plus the `is_system`-protected
  `trinity-system`, and the ent#128 "Trinity-installable agent" work may convert
  bundled templates to `github:` and shrink it further. When it is picked up,
  prefer extending `initialize_github_sync` (which already gates on a running
  container, creates the repo with visibility, pre-reserves the branch, writes
  the row, rolls back on failure, and audits) over a second engine — the gap is
  only the PAT source. Two traps are recorded in the implementation plan:
  `initialize_git_in_container` must be passed `working_branch=None` for
  source-mode, and its `git add .` over `/home/developer` needs
  `.claude/.credentials.json` added to `_GITIGNORE_PATTERNS` first.

- **Source of truth**: `services/agent_service/repo_binding.py` (orchestration),
  `services/agent_service/fork_to_own.py`
  (`inspect_or_create_destination_repo` — the shared destination primitive;
  reuse/refuse **policy** stays in each caller because the create path's reuse
  branch *is* its template-tip SHA comparison),
  `services/git_service.py` (`rebind_origin_and_push`,
  `NO_WRITE_CREDENTIALS_MESSAGE`), `db/schedules/git_config.py`
  (`rebind_git_config` — the CAS), `routers/git.py` (endpoint + status + locks +
  audit), `services/agent_runtime_state.py` (`agent:bind_op:` /
  `agent:bind_dest:` exemptions), `models.py` (`BindAgentRepoRequest` /
  `BindAgentRepoResponse`), `src/frontend/src/components/GitPanel.vue`,
  `src/mcp-server/src/tools/git.ts`.
- **Flow**: `docs/memory/feature-flows/agent-repo-binding.md`
- **GitHub Issue**: trinity-enterprise#109 (Epic ent#122); supersedes ent#230

---

### 11.13 GitHub-Repo Import Intents — fork / copy / clone (trinity-enterprise#15)

- **Status**: 🔨 In development (2026-08-06)
- **Description**: Creating an agent from a `github:owner/repo[@branch]` template
  accepts an explicit **`import_intent`** — `fork` | `copy` | `clone` — so the three
  user intents ("start from someone else's agent and own my changes" / "give me a
  point-in-time snapshot, no upstream tie" / "this is my agent's repo") stop sharing
  one one-size clone flow. Absent intent → today's behavior exactly (clone semantics;
  fork when a `fork_to_own` block is present) — fully additive.
- **FR-1 — Intent mapping (parameterizes existing machinery, no new clone engine)**:
  - `fork` → the ent#93 fork-to-own path unchanged; requires the `fork_to_own` block
    (400 `FORK_PARAMS_REQUIRED` without it).
  - `clone` → today's default `github:` path unchanged (`source_mode` true/false as
    before); a stray `fork_to_own` block with explicit `clone`/`copy` intent is a
    400 `INTENT_FORK_BLOCK_CONFLICT` (presence-triggered forking would silently
    create a GitHub repo against stated intent).
  - `copy` → **backend-materialized snapshot** (new): staging clone
    (`--depth 1 --single-branch --branch <source_branch or repo default>` — `@branch`
    is honored) via the fork-to-own git machinery (disk-backed `/data` staging, PAT
    via `GIT_CONFIG_*` env, output scrubbed), `.git` stripped, then the workspace
    volume is pre-populated via the deploy-local primitive
    (`_prepopulate_workspace_from_template`, `.trinity-initialized` included) BEFORE
    the container exists. The container carries **no GitHub env and no PAT**; no
    `agent_git_config` row is written (not sync-polled, git endpoints refuse as for
    `local:` agents); the PAT is used server-side only and persisted nowhere.
- **FR-2 — Copy-mode guards**: empty source (zero files staged) → 400
  `COPY_SOURCE_EMPTY`, never a green blank agent. Private-no-PAT → the ent#123-style
  combined named 400; transient staging failure → 502, fail-fast pre-side-effect.
  Copy does NOT run the ent#123 tokenless source-mode gate (that 400 protects
  boot-time push; copy never pushes — tokenless public copy is legal for any
  `source_mode`). Symlinks in the staged tree are preserved only when their target
  resolves inside the tree; escapers are dropped with a warning; never followed.
  Copy + `ephemeral` → 400 `COPY_EPHEMERAL_UNSUPPORTED` (ghosts are volume-less by
  the ent#69 invariant; the snapshot lives on the workspace volume).
- **FR-3 — Provenance**: `import_intent` + source repo + cloned SHA are recorded in
  the create audit entry's details; the container carries a `trinity.import-intent`
  label. No schema column in v1 (volume-loss rebuild of a copy agent yields an empty
  workspace by design — a snapshot must not silently re-clone CURRENT upstream; the
  documented mitigations are #1169 data export + the advisory compat check going red).
  Own-it-later path: **Initialize GitHub Sync** (copy agents are the same class as
  `local:` agents; `bind-to-own-repo` refuses `BIND_NO_GIT_CONFIG` by design).
- **FR-4 — Inline compatibility check (reuses #668 wholesale)**: the Create Agent
  flow ends with a post-create validation step that polls the existing
  `GET /api/agents/{name}/compatibility` (STATIC only; AI stays on-demand), gated on
  agent-server readiness — a REAL `/info` response, discriminated as **200 without a
  `message` key** (the backend proxy fail-opens to 200 + a fallback body carrying
  `message` while the container is mid-clone, so a bare 200 is NOT readiness; Docker
  "running" races the clone for fork/clone intents and false HARD failures would
  persist via the results upsert; old agent images without the endpoint honestly land
  in the timeout state) — with an honest "agent failed to start" branch on a
  non-running container (checked periodically). Non-blocking — the agent exists
  regardless.
- **FR-5 — Trigger-boundary idempotency (Invariant #18)**: `POST /api/agents` accepts
  `Idempotency-Key` (scope `agent_create:{user_id}` — the scope folds the caller so
  another user's identical key can never replay a foreign create response); replay
  returns the original response + `X-Idempotent-Replay: true`; in-flight duplicate
  409 is named distinctly from name-taken 409. MCP `create_agent` derives a
  deterministic key from call args (name included) so long fork creates survive MCP
  client retries.
- **FR-6 — Surfaces**: UI Create Agent modal gains a 3-way intent selector on the
  free-form GitHub path (default `clone`; fork reveals the existing destination/PAT/
  visibility fieldset; copy explains the no-upstream contract + own-it-later); MCP
  `create_agent` takes `import_intent: "copy" | "clone" | "fork"` and, since
  trinity-enterprise#1007, a `fork_to_own: {destination_repo, private?}` block — the
  same `ForkToOwnRequest` the REST body takes, minus `github_pat` (MCP tool args land
  in transcripts, so a PAT arg would persist there in plaintext; the audit row records
  the tool, outcome and target agent, never the arguments themselves). The fork would
  therefore spend the caller's saved personal token (#3164), which the backend does only for
  a signed-in session (trinity-enterprise#719), so over MCP every key gets the named 400
  `FORK_PAT_REQUIRED` and a fork is created from the web UI. REST behaviour and the `agents.manage` create gate
  are unchanged (`tests/unit/test_ent1007_mcp_fork_body.py` validates the MCP body
  through `AgentConfig`). Fork-scope failures name the alternative intents (never
  silent auto-degrade). `fork_to_own: required` catalog templates reject non-fork intents.
- **Source of truth**: `services/agent_service/snapshot_import.py` (copy staging),
  `services/agent_service/crud.py` (intent gates + wiring),
  `services/agent_service/deploy.py::_prepopulate_workspace_from_template` (reused),
  `models.py::AgentConfig.import_intent`, `routers/agents.py` (idempotency),
  `src/mcp-server/src/tools/agents.ts`,
  `src/frontend/src/components/CreateAgentModal.vue` + `ImportValidationStep.vue`.
- **GitHub Issue**: trinity-enterprise#15 (Epic ent#122)

### 11.14 Creation-Time Canonical `.gitignore` Seed (#2069)
- **Status**: ✅ Implemented (2026-08-16)
- **Description**: The canonical fleet-wide ignore list `_GITIGNORE_PATTERNS` was
  applied at exactly two operator-initiated moments — the on-Push migration
  (`_migrate_workspace_gitignore`) and the init-path merge
  (`initialize_git_in_container` step 2) — and **never at agent creation**.
  Meanwhile the in-container 15-min auto-sync loop is on **from birth** for the
  `GIT_SYNC_AUTO` set (non-source-mode / fork-to-own `github:` agents), so such an
  agent auto-committed `.trinity/` runtime state, `.claude/projects/`, `content/`
  and the root-level `.env` / `.mcp.json` into its **user-owned** repo on the first
  cycle — before any Push could migrate the list (a credential-leak-into-a-private-repo
  hygiene hazard + the #1595/#1596 unbounded-`.git`-bloat class). #1908 fixed only the
  bundled templates; external `github:` templates are the general case. This lands the
  merged list on disk **after** startup.sh finishes ALL its git setup and **before**
  the first auto-sync cycle can commit — the bounded fix until #1703 (repo root ≡
  `$HOME`) retires this compensation layer.
- **Key Features**:
  - **Reuses `_build_gitignore_merge_command`** verbatim — `_GITIGNORE_PATTERNS`
    stays the single source of truth; no fourth call site with its own list (one
    backend `docker exec`, nothing moves into the agent-server / Invariant #5). An
    AST writer-SET guard pins both the merge-command callers and the
    `_GITIGNORE_PATTERNS` name-refs (`tests/unit/test_2069_gitignore_merge_caller_guard.py`).
  - **Readiness-gated, not filesystem-gated**: `merge_gitignore_after_clone` polls the
    agent-server `/health` (a **direct** `agent_httpx_client` probe, never the masking
    backend proxy) ∧ `/home/developer/.git` present. The server is launched **once**,
    at `startup.sh:517`, strictly after the whole clone→tar→checkout→remote-config git
    block — so `/health` responding proves startup.sh is past all working-tree mutation
    (no `git checkout` can revert the merge) while still ~900s before the auto-sync
    loop's first cycle. The `.git`-present arm skips a failed clone (Push migration is
    the backstop). Correctness does **not** depend on the 900s pre-first-cycle sleep.
  - **Fire-and-forget** (`spawn_gitignore_merge_after_clone`, mirroring
    `activity_service.spawn_close_execution_activity`): zero creation latency, bounded
    by a monotonic deadline (`_MERGE_READY_TIMEOUT_SECONDS`, default 1800, env-tunable,
    sized to a slow full-history clone + startup — decoupled from the 900s cycle) and a
    module-level `asyncio.Semaphore` so batch creation can't starve the shared 4-thread
    Docker pool. Every exec/HTTP is `asyncio.wait_for`-bounded (that frees the task; the
    exec's pool thread is freed by `execute_command_in_container`'s own enforced
    `timeout`, #2969). Non-fatal — logs and swallows on any failure.
  - **Merge-only at creation = PREVENT** (no `_build_rm_cached_ignored_command`): the
    generated `.env`/`.mcp.json` are written post-clone as **untracked** files, so a
    merge-installed `.gitignore` stops `git add -A` from ever staging them. A template
    that *committed* a credential file (an unusual subclass) stays tracked and is
    remediated on the first operator Push + retired by #1703 — no creation-time untrack.
  - **Gated on the ENV `GIT_SYNC_AUTO`-baking predicate** via the shared
    `_git_auto_sync_baked(config, github_repo, github_pat, fork_upstream)` helper (the
    single owner of "does this agent bake `GIT_SYNC_AUTO`", used at both
    `crud.py::_apply_github_env` and the merge spawn), so the merge covers exactly the
    population whose loop auto-commits — **ephemeral non-source `github:`+PAT ghosts
    included** (the DB-flag block excludes them via `and not config.ephemeral`, but the
    baked env does not, and a ghost is never operator-Pushed). Source-mode stays
    excluded — the uncommitted `.gitignore` change would block a pull-only agent's next
    `git pull`; a non-source/fork agent's first auto-commit turns it into the committed fix.
  - **Idempotent (#953)**: the `grep -qxF` gate means a template already shipping the
    patterns shows no `M .gitignore` drift against `origin`; a template carrying the
    stale wholesale `.trinity/` line gets a *legitimate* supersede→append (#2070).
  - **Fleet remediation (T1)**: the same spawn is wired into `start_agent_internal`
    (gated on the DB `auto_sync_enabled` flag — ghosts never recreate, so the ephemeral
    gap does not apply here), so already-leaking existing agents converge on their next
    base-image-drift recreate / restart. Touches neither `sync_to_github` nor the Push
    migration — an additive convergence path, no behaviour change on Push.
  - **Known limitation**: a backend restart within the readiness-wait window loses the
    in-memory `create_task`; the Push migration remediates and #1703 is the structural fix.
- **Source of truth**: `services/git_service.py`
  (`merge_gitignore_after_clone` / `spawn_gitignore_merge_after_clone` /
  `_git_auto_sync_baked`), `services/agent_service/crud.py`
  (`_apply_github_env` predicate unification + `_materialize_agent_files` spawn),
  `services/agent_service/lifecycle.py` (`start_agent_internal` T1 spawn).
- **Flow**: `docs/memory/feature-flows/git-sync-health.md`
- **GitHub Issue**: #2069 (sub-issue of Epic #1045)
- **Follow-up (filed separately)**: `GIT_SYNC_AUTO` is baked for ephemeral ghosts at
  all, contradicting the "ghosts never auto-push" intent — a distinct pre-existing bug;
  #2069 only ensures the merge *covers* everyone who auto-syncs.

---

### 11.15 Canonical `.gitignore` Precedence and Sweep Reporting (#2529)
- **Status**: ✅ Implemented (2026-09-07)
- **Description**: Both writers of an agent's `.gitignore` **appended**, and git is
  **last-match-wins**. So the canonical `_GITIGNORE_PATTERNS` block — appended to the
  END of the file on every Push — silently reversed every `!negation` the agent wrote
  above it, and `_build_rm_cached_ignored_command` then `git rm --cached`'d the files
  those negations were protecting, inside an unrelated sync commit that named none of
  them. Two confirmed field instances: an internal fleet agent on 2026-07-30 (causing
  commit `47efd80`, a commit about skill scripts that does not touch `.gitignore` at
  all) and corbin on 2026-09-02, hand-restored with the comment *"Negation must stay
  LAST in this file."* Casualties include **`.env.example`** — compat check **F-004**
  requires it and `credential_requirements_service` reads it, so an agent that ships
  one lost it on its first Push and then failed its own compatibility contract — and
  **`.claude/settings.json`**, whose negation was the escape hatch #2036's own
  rationale offered (since trinity-enterprise#708 no negation is needed: the file
  is no longer a canonical ignore, and only a copy carrying container paths or
  credential-bearing keys is kept out of a commit). `#1703` (repo root ≡ `$HOME`) retires this whole layer
  structurally; until then this is the correctness fix, designed as the steady state
  because #1703 is P3, unassigned and a decision issue first.
- **Key Features**:
  - **TWO managed regions, not one.** The merge is a **normalize-and-rebuild**: it
    strips canonical / superseded / marker lines *wherever* they appear, then writes
    `[DEFAULTS block][user region, original order][PROTECTED floor]`. Idempotent by
    construction (a second run computes byte-identical output) and the file is written
    only when the computed content differs, so the 15-minute auto-sync loop has nothing
    to re-commit. One block provably cannot carry both *defaults the user may override*
    and *guarantees the user may not* — see the next two entries; that is the whole
    reason there are two regions and four marker lines.
  - **Defaults region (top) — agent negations win.** Anything the agent writes below
    the block beats a canonical default, so `!.env.example`, `!.claude/settings.json`
    and `!**/.env.example` hold **without having to be the file's last line**.
  - **Protected floor (bottom) — NOT overridable.** The seven credential patterns
    (`.env`, `.env.*`, `.mcp.json`, `credentials.json`, `*.pem`, `*.key`, `.ssh/`) plus
    their two canonical negations (`!.env.example`, `!.mcp.json.template`), and
    `.trinity/*` with the 8 `!` re-includes derived from `_TRINITY_AUTHORED_PATHS`, sit
    **below** the user region. Floor membership is decided against
    `services/credential_paths.py` — the platform's own answer to *"is this secret
    material"* — **not** against the source file's comment headings: `.ssh/` sits under
    "Instance-specific directories" and was consequently missed on the first pass, which
    left a fleet agent carrying `!.ssh` (with no `.ssh/` line of its own) newly committing
    `.ssh/id_rsa` on its migration Push. Pinned by
    `test_2529_gitignore_precedence.py::test_credential_bearing_defaults_are_all_in_the_floor`
    and `::test_a_user_negation_cannot_un_ignore_ssh_key_material`. Two reasons, both measured: (1) hoisting a single block would flip
    every currently-**inert** credential negation in the fleet live in one Push — today
    a user's `!.env` with no `.env` line gets `.env` appended *below* it, so `.env` **is**
    ignored; hoisting reverses that, and the unattended 15-minute `git add -A` commits
    the result to the user's GitHub repo (the #458 class, on the path nobody watches).
    (2) A user `*.sh` below a hoisted block would beat `!.trinity/setup.sh` —
    trinity-enterprise#76 / #1704 reintroduced, failing *quietly* (never `git add`-ed
    rather than untracked, because the rm-cached pathspec still exempts it).
    `_GITIGNORE_PROTECTED` is **derived** as a filter over `_GITIGNORE_PATTERNS`, not a
    second hand-written list, so a new authored path is still one edit and the two
    cannot drift (#2070's principle).
  - **AC-1 is rule (b): untrack only when no agent-authored negation covers it** —
    enforced by **git itself**, not by an allowlist. Once the canonical block sits above
    the user's rules, `git ls-files -ci --exclude-standard` no longer reports a path an
    *effective* negation covers. Rule (a) as literally worded ("never untrack a path
    already tracked before that Push") was rejected: it would delete #462's purpose and
    #1596's more sharply still — #1596's patterns exist to untrack *long*-committed
    `node_modules/`, so any recency window defeats them outright.
  - **Dir-form residual — reported, not converted.** 23 of the 59 canonical patterns are
    dir-form (`content/`, `node_modules/`, `.venv/`, `.claude/projects/`, …). Git does
    not descend into an excluded directory, so a negation beneath one is inert **at any
    position** — the exact trap #2070 fixed for `.trinity/` by going contents-only. The
    contents-form conversion (`content/` → `content/*`) is recorded and **rejected on
    cost**: forcing git to descend and stat a `node_modules/`-sized tree on every
    `status`/`add` is the whole reason dir-form exists. The residual is surfaced instead,
    via `shadowed_negations`.
  - **Three honest report fields on `GitSyncResult`**, populated on **all four**
    post-sweep returns (200 / 409 / non-200 / exception — the index mutation has already
    happened by then): `removed_paths` (tracked → untracked by this Push),
    `unignored_paths` (newly un-ignored and still untracked — the inverted-duplicate
    case), `shadowed_negations` (`"!rule -> deciding managed pattern"`, the dir-form and
    protected-floor residuals). The verdict comes from **`git check-ignore -v`**, never a
    reimplemented matcher — and from the deciding **pattern text**, never the exit code,
    which is 0 even when the deciding rule is itself a negation.
  - **Five surfaces, one of which outlives the session.** API response, `git_sync` MCP
    tool result, UI toast, the commit message, and — because both field incidents were
    unattended and surfaced two months late — an **operator-queue entry**
    (`gitignore_untracked`, the #1595 `git_bloat` precedent). **Every one of the five
    gates on `GitignoreSweep.changed_tracking` — `removed` OR `unignored` — never on
    `removed` alone.** The rebuild can change what is in the repo in *both* directions,
    and the addition is the worse half: a removal is recoverable from the working tree,
    whereas a newly un-ignored path is already in the remote's history and may need a
    credential rotated. `shadowed` is deliberately **not** in the gate — it is standing
    advice about the file, not a change this Push made, so including it would file an
    alert on every single Push of every agent with a dir-form negation. An
    unignored-ONLY entry files at `medium`, not `high`: `unignored` is
    `after − before` across two execs against a live container, so a file the agent's
    own session creates in that window lands there too, whereas a removal is a
    confirmed destructive act. That entry is **budgeted**
    (#1677, through `platform_alerts.observe` as kind `gitignore_untracked`), unlike its unbudgeted `git_bloat`/`sync_failing`
    siblings: their cadence is the 60-second platform poller's, while this one fires from
    `sync_to_github`, which the `git_sync` MCP tool lets an agent-scoped key drive on itself
    — a repeated `git add -f <ignored>` + sync loop yields a fresh `removed` set each time,
    and each set is its own subject (a digest of the direction-tagged change set; it never expires). A repeat of the same set collapses onto a pending row; each reading carries its own `push_id` (a material key), so after a person ends the row the next untracking Push, the same set included, files a new row at once. Its `gitignore-untracked-` prefix is reserved
    so an agent cannot pre-create the id and suppress its own alert through the sink's
    `on_conflict_do_nothing`. The commit-message half is
    explicitly **best-effort**: `git rm --cached` only *stages*, and if the in-container
    auto-sync loop commits first the deletions ride in someone else's commit — which is
    exactly what `47efd80` was. The operator-queue entry is the surface that does not
    depend on who commits. Failure-path honesty: the router's `HTTPException` keeps only
    `detail`, so the summary line is appended to `result.message` **inside**
    `sync_to_github` rather than special-cased per status code.
  - **Report, never block.** An inverted user duplicate (`!.env.production` above the
    user's own `.env.*`) becomes tracked and is reported via `unignored_paths`. A
    blocking detect-and-refuse was considered and rejected by the issue author: *"A
    blocking detect-and-refuse on unattended crons trades a wrong repo for a frozen one
    — and the frozen one is harder to notice because nothing changes. Proceed and
    report."* The protected floor makes it structurally impossible for the cases where
    it is dangerous.
  - **Merge-command hardening** (each reproduced before being fixed): the strip `grep`
    is a real command in the `&&` chain with an explicit `rc<=1` check, because a failure
    inside a process substitution is invisible (`cat` still exits 0) and the `mv` then
    replaces the user's `.gitignore` with the block alone — data loss, reproduced on the
    real base image with a mode-000 file; `LC_ALL=C grep -a`, because without `-a` a
    `.gitignore` carrying a NUL byte makes grep print `binary file matches` and emit
    **zero** lines while exiting **0**, dropping the whole user region past even the
    status check; the strip list carries each pattern **twice, bare and `\r`-suffixed**,
    so a CRLF canonical copy is stripped instead of surviving below the block and still
    overriding; `[ -e .gitignore ] || : > .gitignore` instead of `touch`, which bumped
    mtime on every Push; and a module-level assertion rejecting an empty or
    newline-bearing pattern, because an empty entry in a `grep -vxF -f` list matches
    every blank line (and without `-x`, every line).
  - **`.trinity/operator-queue.json` stays ignored** — deliberately **not** added to
    `_TRINITY_AUTHORED_PATHS`. It is a live approval queue rewritten continuously;
    committing it would put a diff in every 15-minute auto-sync cycle and push approval
    payloads into the user's repo. Same call #919 / Invariant #8 made for
    `.trinity/pipelines/` (definitions committed) vs `pipeline-state/` (state not).
    Reviewed, not forgotten. If the fleet decides an orchestrator's approval record must
    survive a rebuild, the answer is a `data_paths` / export mechanism, not a git commit
    per 15 minutes.
  - **Known contamination, stated**: `unignored_paths` is computed as `after − before`
    across two execs against a **live** container, so a file the agent's own session
    creates in that window is reported as newly un-ignored. Folding both probes into the
    two execs the Push already ran narrows the window; it does not close it. The field is
    advisory.
  - **The 14 bundled templates are regenerated with the markers** so #1908's
    byte-identity property — the zero-drift guarantee #953 depends on — still holds.
    Without it the merge against a pristine bundled template yields `M .gitignore`,
    39 insertions / 37 deletions, on every template-derived agent.
  - **CI direction fixed**: `test_github_init_gitignore.py::test_doc_and_constant_in_sync`
    asserted `constant ⊆ doc` only, which is exactly why the guide could carry
    `!.env.example` for months while the constant did not. It is now set **equality**,
    and `test_1908_bundled_template_gitignore.py::ALLOWED_NON_CANONICAL` shrinks to empty.
- **Source of truth**: `services/git_service.py` (`_GITIGNORE_PROTECTED`, the four
  `_GITIGNORE_BLOCK_*` / `_GITIGNORE_FLOOR_*` markers, `_build_gitignore_merge_command`,
  `_build_rm_cached_ignored_command`, `_build_shadowed_negations_probe`,
  `GitignoreSweep`, `_migrate_workspace_gitignore`, `sync_to_github`),
  `db_models.py::GitSyncResult`, `routers/git.py`, `src/mcp-server/src/tools/git.ts`,
  `src/frontend/src/composables/useGitSync.js`.
- **Flow**: `docs/memory/feature-flows/github-sync.md`, `docs/memory/feature-flows/git-sync-health.md`
- **GitHub Issue**: #2529 (continuation of #2069 / #2070)

---

### 11.16 Credential-Free Git Remotes (trinity-enterprise#615)

- **Status**: ✅ Implemented.
- **The defect**: every agent's remote was persisted as
  `<scheme>://oauth2:<PAT>@<host>/<org>/<repo>.git`, putting the fleet-wide
  GitHub token in two places — **`.git/config` on the workspace volume** (at
  rest, readable by the agent's own `Bash` tool for the life of the container)
  and **git child argv**, because git expands the stored URL into
  `git-remote-https`'s argv on every fetch and push, including the 60s
  sync-health poll. The argv half has a platform-side sink: `ps` → the agent
  server's reaped-cmdline logging → Vector → the host log files → the logs API
  → another agent's LLM context. ent#292 closed the last hop of that chain and
  was rated P0; this closes the cause.

- **FR-1 — No code path builds a credential-bearing remote URL.** All four
  producers are gone: `git_service._git_remote_url` (deleted; its three call
  sites use `_credentialless_remote_url`), `startup.sh`'s PAT-bearing
  `CLONE_URL` branch (one credential-less form), `template_service.clone_github_repo`
  (deleted — dead, and it passed a token URL as **argv** to `subprocess.run` on
  the backend host) and `skill_service._authenticated_url` (split into
  `_normalized_url` + `_auth_pat_for`; that one was LIVE, leaving the platform
  PAT at rest in `/data/skills-library/*/.git/config` on the `~/trinity-data`
  **host bind mount**, and so in every backup and snapshot of it). Guarded over
  **both** trees by `tests/unit/test_ent615_token_free_remotes.py`, with **zero**
  allowlist entries — an entry there is a review smell.

- **FR-2 — The credential arrives per operation, over stdin.** A git credential
  helper (`docker/base-image/git-credential-trinity.sh`, installed root-owned
  at `/usr/local/bin/git-credential-trinity`) answers git's credential protocol
  on stdin/stdout, which never reaches argv and is never persisted. Registered
  in `/etc/gitconfig` as **`trinity`**, never as the filename — git prepends
  `git-credential-` to any non-absolute helper value, so the filename resolves
  to a command that does not exist and the helper silently never runs.
  Registered **unscoped**, because `TRINITY_GIT_BASE_URL` is a runtime value a
  build-time `credential.<base>.helper` could not know; the helper resolves the
  allowed origin itself and matches protocol + host **exactly, port-inclusive**.

- **FR-3 — Resolution order is `.env` → baked env → harvest file**, the
  INVERSE of `startup.sh`'s, and deliberately: `startup.sh` runs at boot where
  baked env is the freshly-recreated truth, while the helper runs in steady
  state where `Config.Env` is immutable without a recreate and `.env` carries
  the live-injected token. A baked-env-first ladder would make a global
  rotation (#1967) a silent no-op until the old token is revoked. `.env` is
  agent-writable, so it is PARSED — never sourced or eval'd.

- **FR-4 — Nothing strips a credential it has not already replaced.** The
  remediation sweep (`git_service.scrub_git_remote_tokens`) installs the
  helper, PROVES it resolves **by exit code** (`git credential fill` prints the
  credential on stdout, and the sweep's output crosses the `docker exec`
  boundary into the platform log and `GitInitResult.error`), harvests only for
  an agent with no other source, and **REFUSES and reports** rather than
  stripping what it could not replace. `startup.sh`'s per-restart rewrite and
  `update_remote_pat` follow the same rule. The orphan class this protects is
  `POST /{agent}/git/initialize`'s: an agent-git-config row, a push with the
  resolved platform PAT, no baked env, no per-agent row, no `.env`.

- **FR-5 — The harvest is a relocation, never a grant.** The rescued
  credential lands in `/home/developer/.trinity/git-credential` (0600, ignored
  contents-only by `.trinity/*` per #2070), the helper's LAST rung — never in
  `.env` as `GITHUB_PAT`, which `startup.sh` exports as `GH_TOKEN` and
  `GITHUB_TOKEN` (authenticating the whole `gh` CLI and REST API) and which
  gates the ent#123 push blackhole. That would be the ent#162 class applied
  fleet-wide. `configure_push_remote`'s gate widens from `GITHUB_PAT` to "a
  credential resolves" — which for an ent#123 tokenless agent is still false.

- **FR-6 — Degrades with a NAMED error.** A helper that resolves nothing emits
  `TRINITY_GIT_NO_CREDENTIAL host=<host>` on stderr (a host, never a value) and
  nothing on stdout; git then fails with "could not read Username … terminal
  prompts disabled", a shape `_AUTH_PATTERNS` already matched. A bare `403` is
  deliberately NOT added: `classify_conflict` evaluates auth patterns first, so
  it would relabel a secondary-rate-limit, a SAML-SSO-enforcement and an
  archived-repo push as "no write credentials".

- **Reaching the existing fleet**: a boot-time one-shot
  (`sweep_fleet_git_remote_tokens`, leader-locked, **not** a recurring service —
  there is no recurring producer left to chase), the `start_agent_internal`
  hook, and `startup.sh`'s conditional per-restart rewrite. The one-shot is the
  reacher that covers a `restart: unless-stopped` container the daemon brings
  back after a host reboot. Runbook:
  `docs/migrations/GIT_REMOTE_TOKEN_SCRUB_2026-09.md`.

- **Explicitly NOT closed**: a prompt-injected agent reading its own
  credential. `GITHUB_PAT` stays in the container env and `.env`, and root
  ownership of the helper is **integrity, not confidentiality**. Blast radius
  is also unchanged — the credential stays fleet-wide. The structural fix is a
  broker outside the container (**trinity-enterprise#558, AAuth**); the cheapest
  real lever that already exists is per-agent, repo-scoped PATs via
  `agent_git_config.github_pat_encrypted` (#1264's machinery, unused).

- **Source of truth**: `docker/base-image/git-credential-trinity.sh`,
  `services/git_credential_helper.py` (byte-identical mirror + the sweep),
  `services/git_service.py`, `docker/base-image/startup.sh`,
  `services/skill_service.py`, `services/skill_source_clone.py`,
  `docker/base-image/agent_server/services/execution_env.py`.
- **Flow**: `docs/memory/feature-flows/github-sync.md`,
  `docs/memory/feature-flows/github-repo-initialization.md`
- **GitHub Issue**: abilityai/trinity-enterprise#615

---

### 11.17 An Agent Created as an Agent Owns Its Repository (trinity-enterprise#705)

- **Status**: 🚧 In review (PR #3020). #3016, #3017 and #3018 have landed.
- **Ruling (2026-09-24):** *the repository is the agent; the container is a cache of it.*
  The 2026-09-24 fleet audit found every git-bound agent with auto-sync off and
  work on container disks that existed nowhere else.
- **Create-time `kind`:** `agent` (the default) or `deployment`, on
  `POST /api/agents` and MCP `create_agent`. An **explicit `source_mode`
  always wins for the mode**. Every auto-pushing agent, including an explicit working branch and
  fork-to-own, also gets freeze-on-failure; a `deployment` never does.
- **`kind` is readable back (trinity-enterprise#1007):** create stamps the effective
  kind (`kind or "agent"`) on the container label `trinity.kind` — no column, no
  migration — and it is returned as `kind` on `GET /api/agents/{name}`, the agent
  list and `GET /api/agents/{name}/info` (MCP `get_agent` / `get_agent_info` pass it
  through). A missing or unrecognised label reads as `null` — **unknown**, never a
  default: agents created before the label, a container rebuilt by
  `recreate_missing_container` (no source survives it; an ordinary recreate copies
  the old labels), a container-less recovered agent and the system agent.
- **An agent** gets a working branch (`trinity/<agent>/<id>`) it alone writes,
  `auto_sync_enabled=1` and `freeze_schedules_if_sync_failing=1`. It only gets
  them **only when the repo is its creator's own and the token can push to
  it**: the token must be the creator's (`per_user`; `per_agent` is accepted for
  future callers, but no create path resolves it today), the template must not
  be a catalog template, the repo's owner must equal the token's GitHub login
  (`GET /user`, case-insensitive), and the #2107 receive-pack probe must say
  `ok`. Being able to push is not owning the repo (PR #3020 ruling, the ent#162
  class): the global platform PAT never qualifies, and neither does a creator's
  own token that can write an org's shared template (a classic `repo` PAT or an
  org-wide fine-grained token). An org-owned repo therefore stays pull-only by
  default; an explicit `source_mode=false` still asks for a working branch.
- **Stays pull-only, with the reason on the create response's `git_mode`:**
  - a deployment
  - an ephemeral ghost (ent#69)
  - no token (ent#123; not a 400)
  - only the platform-wide token (never probed)
  - a catalog template (shared by definition; never probed)
  - a repo the token's login does not own, or a login that could not be read
    (never probed; the reason points to fork-to-own)
  - a refused probe (a template someone else owns — never branches pushed
    into it, the ent#162 class; the reason points to fork-to-own)
  - an unverifiable probe
- **Fork-to-own** gets the trio (it owns its fork). **Cornelius** is pinned
  pull-only: it is built from a shared public upstream.
- **Other create paths:** `trinity deploy --repo` sends `kind: "deployment"` (it
  deploys a codebase); a system manifest takes `kind` per agent (below).
- **Asked in the UI and the manifest (trinity-enterprise#704):**
  - the create modal asks "What is this repository?" (an agent / a deployment
    of a codebase) exactly when the answer can matter: a custom repository with
    the *clone* intent. It is never asked for blank or local agents, copy or
    fork, a fork-to-own template, or a GitHub template from the list — every
    list template is a shared catalog entry, always pull-only whatever `kind`
    says (fork it to keep the agent's work in git). Unasked, no `kind` is sent.
  - the create response's `git_mode` is shown after creation, and it says so
    plainly when an agent was created pull-only, with the reason.
  - the Git panel shows the binding as a badge (`Agent · own branch` /
    `Agent · own repo` / `Pull-only`). The badge and the post-create notice key
    on whether the agent **pushes** (`git_mode.pushes`, `db_config.pushes`),
    never on `source_mode` alone: a fork-to-own agent is source-mode and
    pushes to its own repo.
  - a system manifest takes `kind` per agent; an unset `kind` uses the create
    default. Export writes `kind: deployment` for a pull-only git member, so a
    deployment stays pull-only across export → redeploy.
- **Not changed:**
  - existing agents (the default applies to new creates; migration is per
    agent and explicit — runbook `docs/migrations/AGENT_WORKING_BRANCH_DEFAULT_2026-09.md`)
  - freeze paging (the `sync_failing` item). Until trinity-enterprise#706
    adds divergence age, the freeze trips on today's trigger: 3 consecutive
    failed syncs (about 45 minutes at the 15-minute cadence), including a
    rebase conflict, which needs a human anyway
  - the pull cycle — on when trinity-enterprise#703 lands
  - divergence-age freeze semantics — trinity-enterprise#706
- **Edition**: open-core (operator ruling 2026-09-25): defaults on the existing
  open-source create and sync paths.
- **Flow**: `docs/memory/feature-flows/github-sync.md`
- **GitHub Issue**: abilityai/trinity-enterprise#705

---

### 11.18 The Container Pulls Origin on Its Own (trinity-enterprise#703)

- **Status**: 🚧 In review. Stacked on #3020; merges after it.
- **Invariant G3:** human and fleet work reaches the agent within a bound.
- **Pull cycle** in the agent server beside the push cycle:
  - on its interval: fetch, then fast-forward or rebase
  - a `trinity/*` working branch also merges `main` in, so human pushes to
    `main` arrive (a merge — the branch is already pushed; conflict aborted)
  - uncommitted edits stashed and re-applied explicitly
  - does not undo a pull over a registered execution (`_safe_to_reset`): a
    conflict is aborted or undone, and recorded; an edit that could not be put
    back is named as kept in `git stash`. Writes outside the process registry
    (Files API, docker exec, web terminal) during the integrate window are not
    protected
  - never STARTS while an execution is in flight or queued, nor over unmerged
    paths (and the push cycle never commits them). The gate is check-then-act:
    admission does not wait for a pull, so a turn accepted during the integrate
    window (fast-forward or merge up to 60 s, rebase up to 120 s, plus the stash
    steps) can read files while HEAD moves. Holding admission during a pull is a
    follow-up.
- **Flag:** per-agent `pull_sync_enabled` (both migration tracks), read live
  each cycle, with `GIT_SYNC_PULL` as the fallback; interval
  `GIT_SYNC_PULL_INTERVAL_SECONDS` (defaults to the push interval), first tick
  offset half an interval from the push loop. The push and pull cycles wait up
  to `GIT_SYNC_LOCK_WAIT_SECONDS` (default 120 s) for the shared repo lock rather
  than skipping, so neither starves the other.
- **Undo is never a reset over a turn:** the pull undoes a collision with
  uncommitted edits by `reset --hard` to its pre-pull HEAD only after
  re-checking that no execution started meanwhile; otherwise the tree is left
  as it is (conflict markers block the next push and pull) and the failure
  says so. `merge --abort` runs only when a merge is in progress.
  - on for new `github:` agents, source-mode included
  - on for existing agents only where auto-sync is already on
  - off otherwise; toggle in Settings → Git sync
- **Observability:** `last_pull_at`, `last_pull_status`, `last_pull_error`,
  `behind_after_pull`, `last_successful_pull_at`, `consecutive_pull_failures`,
  `consecutive_pull_skips` in `sync-state.json`, persisted on
  `agent_sync_state`. A failed pull never
  counts toward the push's `consecutive_failures`.
- **Edition**: open-core (operator ruling 2026-09-25).
- **Flow**: `docs/memory/feature-flows/git-sync-health.md` §1d
- **GitHub Issue**: abilityai/trinity-enterprise#703

### 11.19 Divergence Age and the Divergence Freeze (trinity-enterprise#706)
- **Status**: ✅ Implemented (2026-09-27) — the rule and the per-agent surfaces (trinity-enterprise#706); the fleet-health, fleet-audit, MCP and agent-card surfaces (trinity-enterprise#707)
- **Problem**: sync health measured whether the last push *succeeded*. An agent 15 commits ahead with auto-sync off never ran a heartbeat, so it never failed, and it rendered as healthy. The schedule freeze (#1808) fired only after three failed syncs, so a work agent whose repository had silently stopped receiving its work kept running on cron indefinitely.
- **Persisted on `agent_sync_state`** (all nullable, no backfill — the clocks start at the first poll after upgrade, which is also the 24 h soak before any divergence freeze can fire):
  - `diverged_since` — the first poll at which the working tuple (origin on the agent's *own* branch, #2105) showed `ahead > 0 or behind > 0`. Set once, cleared when both are known 0 (a known `ahead == 0` with `behind` unknown means "no upstream" and also clears). An uncomputable `ahead` neither starts nor clears it.
  - `dirty_files` — the porcelain change count the status call already computes (ignored paths excluded, untracked included).
  - `dirty_since` — the first poll at which `dirty_files > 0`; cleared at 0. A separate episode from divergence (no carry-over when the dirt becomes a commit).
  - `last_successful_push_at` — the later of the heartbeat's own record (#3011) and an operator Push (`agent_git_config.last_sync_at`); on an agent image older than #3011, the last `success` cycle. Monotonic; a future or unparseable agent value is rejected.
- **One policy, one module**: `services/sync_freeze_policy.py` (stdlib only), vendored byte-identically to `src/scheduler/sync_freeze_policy.py` with a parity test. Constants, not env knobs: 3 failed polls, 24 h divergence, 24 h dirt, 7-day no-heartbeat floor, 15-minute observation freshness.
- **Work agent** = `source_mode = 0 OR auto_sync_enabled = 1` (a working branch, or fork-to-own / bound-to-own that auto-syncs). Everything else is a *deployment*. Known gap: a fork-to-own or bound agent whose owner turned auto-sync off reads as a deployment.
- **State rules** (first red names the reason; the rest append):
  - `unknown` — no row, or never observed.
  - `red` — the last sync failed (any binding); a work agent diverged for more than 24 h; a work agent dirty for more than 24 h; auto-sync on with no heartbeat for 7 days (measured from the git binding's creation when no heartbeat was ever recorded).
  - `yellow` — a work agent diverged for 24 h or less; a deployment diverged at any age, or dirty for more than 24 h. A deployment is never red on age and never freezes: a deployment being behind is normal.
  - `green` — otherwise.
  - The reason is operator-readable (`diverged 31 behind / 0 ahead for 26h`, `last sync failed (seen on 3 polls)`, `dirty: 791 files uncommitted for 30h`, `auto-sync on, no heartbeat for 9d`), and a stale observation (last poll older than 15 minutes) is named in it. A recommendation names the fix (`credential is read-only`, `push via git_sync strategy=pull_first`, `deployment: turn auto-sync off`, `enable auto-sync`, `pull via git_pull`).
- **The freeze**: `should_freeze = freeze_schedules_if_sync_failing AND (sync_failing OR (work agent AND diverged > 24 h AND the observation is fresh))`. `sync_failing` is unchanged from #1808 and applies to any binding. The freshness guard fails open: the poller writes nothing for an unreachable agent, so a stale `diverged_since` must never keep an agent frozen after it may already have pushed. Enforced by the scheduler's own DB gate (the vendored copy of the shared policy module), which stays fail-open and writes the reason into the skipped execution's `skip_reason`; `GET /api/agents/sync-health` still surfaces the verdict (`freeze`) for operators. Un-freezing is automatic: the gate reads live state, so the next cron tick after divergence clears fires.
- **One operator-queue item per episode**: when a divergence freeze is in force, the poller (inside its leader lease) observes one `sync_diverged` condition through `platform_alerts.observe` (subject `sync_diverged:<agent>`, type `sync_diverged`, #3254); one pending row per subject collapses repeat polls, restarts and a fail-open double leader onto one row, re-read at most every 6 h while the episode lasts. The prefix is platform-reserved so an agent cannot pre-create the id and silence its own alarm. The item carries counts, the episode start and the recommendation — never raw error text. The platform ends it when the episode ends (`diverged_since` clears); a later episode files a new row even when a person ended the last one: `diverged_since` is the kind's material key, so a person's ending snoozes re-reads of its own episode only (#3254). No item is filed for red-but-not-frozen; an item already open stays until its episode ends, even when `sync_failing` takes over the freeze.
- **Surfaces (this slice)**: `GET /api/agents/sync-health` and `GET /api/agents/{name}/git/sync-state` (and therefore MCP `get_git_sync_state`, a pass-through) carry `state`, `reason`, `recommendation`, `binding`, `freeze`, the ages and the new columns; pre-existing keys are unchanged. The dashboard dot renders the backend's state and shows the reason on hover. The fleet surfaces follow below.
- **Fleet surfaces (trinity-enterprise#707)** — read path only; the poller and the rule are unchanged, and every surface reads the same shared query (`db.list_sync_health_rows`) and the same verdict:
  - **Fleet health** (`GET /api/monitoring/status`, MCP `get_fleet_health`): each agent carries a `sync` block — `binding` (agent / deployment), `auto_sync_enabled`, `ahead`, `behind` (origin on the agent's own branch), `dirty_files`, `last_successful_push_at`, `divergence_age_s`, `state`, `reason`, `recommendation`, `frozen` — or `sync: null` when the agent has no git binding. The response gains `sync_summary` = `{git_bound, diverged, frozen, auto_sync_off, dirty, red, yellow}`. A red agent gains one `issues[]` entry, `sync: <reason> — <recommendation>`, so every existing consumer of that list sees it. Sync is an **annotation** (the heartbeat precedent): it never changes an agent's `status`, the fleet sort, or the healthy/degraded/unhealthy counts. A fault in the sync read degrades to `sync: null` / `sync_summary: null`, never to the "aggregation failed" payload.
  - **Fleet sync audit** (`GET /api/fleet/sync-audit`, and new MCP `get_fleet_sync_audit`): the pre-#707 entry and summary keys are unchanged, except that `dirty_tree` is now real (`dirty_files > 0`) instead of a hard-coded `false`, so the summary's `in_sync` / `dirty` are real too. Each entry adds `ahead`, `behind`, `dirty_files`, `diverged_since`, `divergence_age_s`, `last_successful_push_at`, `state`, `reason`, `recommendation`, `binding`, `auto_sync_enabled`, `frozen`; the summary adds `diverged`, `frozen`, `auto_sync_off`, `red`.
  - **Access**: both are scoped by the caller's accessible agents — admins see every agent, others their owned and shared agents. An agent-scoped MCP key resolves to its owner and sees the owner's set: an orchestrator's fleet sweep runs as an agent, and the same key already lists those agents through `get_fleet_health`.
  - **No raw error text**: a surface's `reason` names what is wrong in platform words (`last sync failed (seen on 3 polls)`) and never carries the agent-written git error. The raw `last_error_summary` stays only on the per-agent reads it was already on (`GET /api/agents/{name}/git/sync-state`, the dashboard batch), where the caller already holds access to that one agent.
  - **Agent card** (Fleet grid tile and Agent Detail → Overview): one sync chip / line — `↑ahead ↓behind · N dirty · pushed <age> ago` — in the state colour (red / yellow / green; nothing for an agent with no observation), with the reason and recommendation on hover. It replaces the tile's `sync failing ×N` and `git ✓` chips, so the chip strip does not grow. The Overview attention count still counts failed syncs.
- **Supersedes**: trinity-enterprise#142's dirty-tree advisory, by the persisted `dirty_files`.
- **Known limitations**: a failed `git status` inside the agent reads as a clean tree and clears `dirty_since` (agent-side; needs a base-image change). The agent writes every one of these numbers, so a compromised agent can misreport them (the existing #1595 trust model). With `SYNC_HEALTH_POLL_INTERVAL_SECONDS` raised above 15 minutes every observation is stale and the divergence freeze cannot fire (`sync_failing` still can).
- **Source of truth**: `services/sync_freeze_policy.py` (+ scheduler mirror), `services/sync_health_service.py`, `services/sync_health_view.py`, `db/sync_state.py`, `src/scheduler/database.py::sync_freeze_reason`; #707: `routers/monitoring.py::get_fleet_status`, `services/fleet_audit_service.py`, MCP `tools/monitoring.ts`, `utils/syncHealth.js::formatSyncSummary`.
- **Flow**: `docs/memory/feature-flows/git-sync-health.md`
- **GitHub Issue**: abilityai/trinity-enterprise#706, abilityai/trinity-enterprise#707

### 11.20 Repo-Scoped Token Seam (trinity-enterprise#1277)
- **Status**: ✅ Implemented (used by 11.21)
- **Priority**: P1
- **Description**: An open-core seam through which a registered provider can supply a short-lived GitHub token scoped to one repository. With no provider registered, resolution is PAT-only and unchanged.
- **Requirements**:
  - **FR-1 — Seam**: `services/github_token_provider.py`. `register_provider(provider)`; `await provider.token_for_repo(repo, permissions=None)` returns a `RepoToken(token, expires_at)`, or `None` when the provider does not cover the repo.
  - **FR-2 — Per-operation resolver**: `await settings_service.resolve_github_token(repo, agent_name, owner_id, permissions) -> (token, tier, expires_at)`. Order: `per_agent` PAT, `per_user` PAT, provider (`app`), `global` PAT, `none`. PAT tiers return `expires_at = None`.
  - **FR-3 — Separate from the create path**: `resolve_github_pat`, `resolve_github_pat_candidates` and `get_github_pat_for_agent` never consult the provider. Their answers are persisted or baked into a container environment, and an `app` token expires within the hour.
  - **FR-4 — No PAT fallback on failure**: when the provider covers the repo and cannot produce a token it raises `GithubTokenUnavailable`, and so does the resolver. The platform PAT is used only when the provider answers "not covered".
  - **FR-5 — Repo form**: only `owner/repo` reaches the provider, with a trailing `.git` removed. A URL, a third segment or a `.`/`..` segment skips the provider tier.
  - **FR-6 — Credential setting**: the provider's credential document, `github_app_credentials`, is a member of `SECRET_SETTING_KEYS`: encrypted at rest, refused in cleartext by the sink guard, included in key rotation.
  - **FR-7 — Scrubbers**: installation tokens (`ghs_<appid>_<JWT>`, about 390 characters, containing `.`, `-`, `_`) are redacted whole by `utils/credential_sanitizer.py` (backend and agent-server copies), `src/frontend/src/utils/scrub.js` and `components/reports/reportSummary.js`.
- **Tests**: `tests/unit/test_ent1277_github_token_resolver.py`, `tests/unit/test_credential_sanitizer_{backend,agent}.py`, `tests/unit/test_ec_input_hardening_properties.py`, `src/frontend/tests/unit/reportSummary.spec.js`
- **GitHub Issue**: abilityai/trinity-enterprise#1277

### 11.21 Use-Time Git Token for Agent Containers (trinity-enterprise#1278)
- **Status**: ✅ Implemented
- **Priority**: P1
- **Description**: When a registered repo-token provider (11.20) covers an agent's repo, the agent's container holds no long-lived GitHub token. It fetches a short-lived, repo-scoped token from the backend for each git or `gh` operation. With no provider registered nothing changes.
- **Requirements**:
  - **FR-1 — Broker flag**: a container in this mode carries `TRINITY_GIT_TOKEN_BROKER=1` and no `GITHUB_PAT`, `GH_TOKEN` or `GITHUB_TOKEN`. Repo and sync variables are baked as before.
  - **FR-2 — One mode decision**: `github_token_provider.wants_broker` decides the mode for agent creation, the recreate matcher (`check_github_pat_env_matches`) and the recreate env writer (`_apply_git_env_from_db`). The flag stands only where the platform PAT would have been baked. A per-agent PAT outranks the provider. A container that was deliberately given no credential stays without one. On an install with no PAT at all, a covered repo uses the broker (11.22 FR-4).
  - **FR-3 — Unknown coverage**: `github_token_provider.coverage(repo)` answers True, False, or None when the provider cannot answer within 5 seconds. On None a container keeps the mode it has; a new agent gets the PAT and converts at its next start.
  - **FR-4 — Leaving the mode**: when the repo stops being covered, the next start recreates the container with the platform PAT. A working-branch agent (`source_mode` false, no per-agent PAT) gets no PAT instead (11.22 FR-6).
  - **FR-5 — Token route**: `GET /api/agents/{name}/git/token`. Only the agent's own key may call it; a person or another agent's key gets 403. It answers 200 `{token, expires_at}` with `Cache-Control: no-store` for a broker-mode container whose repo resolves to the provider tier, 204 otherwise, and 503 when the provider covers the repo and cannot produce a token or the container cannot be read. It never returns a PAT. The route is on the own-runtime allowlists (`_EPHEMERAL_ALLOWED_ROUTES`), so an ephemeral agent's key and an agent owned by a Workspace-only person can reach it.
  - **FR-6 — Credential helper**: with the flag set, `git-credential-trinity` asks the route first, sending the agent key to `curl` on stdin. 200 yields the token with username `oauth2`. 204 continues to the existing sources. Any other outcome, including a missing backend URL, agent key or agent name, yields no credential and the stderr marker `TRINITY_GIT_NO_CREDENTIAL host=<host> broker=<status>`; the existing sources are skipped.
  - **FR-7 — `gh`**: `/usr/local/bin/gh` wraps the real `gh`. In broker mode with no token in the environment it asks the credential helper on every call and sets `GH_TOKEN` for that call. The token covers what the provider grants, which can be narrower than a PAT.
  - **FR-8 — Boot**: `startup.sh` treats the flag as a resolving credential without a network call, and removes `GITHUB_PAT`, `GH_TOKEN` and `GITHUB_TOKEN` lines from the workspace `.env`, which the agent server re-reads at every spawn.
  - **FR-9 — Rotation**: a platform PAT rotation skips broker-mode containers (reported as `skipped_token_broker`). A container that cannot be read is reported as `failed` and gets no token.
  - **FR-10 — Narrower reach**: a converted agent's token covers one repo. Private plugin marketplaces, submodules in other repos and `gh` calls against other repos lose the access the platform PAT gave them.
  - **FR-11 — Harvest**: the credential harvest file never stores a `ghs_` token.
- **Tests**: `tests/unit/test_ent1278_git_token_broker.py`, `tests/unit/test_ent109_git_env_seam.py::TestBrokerMode`, `tests/unit/test_ent123_tokenless_clone.py`, `tests/unit/test_ent615_token_free_remotes.py`
- **GitHub Issue**: abilityai/trinity-enterprise#1278

### 11.22 Backend GitHub Calls Through the Repo-Token Provider (trinity-enterprise#1279)
- **Status**: ✅ Implemented
- **Priority**: P1
- **Description**: Backend-side GitHub reads, probes and clones use the repo-token provider (11.20) where it covers the repo, so an install with a provider and no PAT can create agents from covered private repositories. Flows that act as a person stay PAT-only and say so. With no provider registered nothing changes.
- **Requirements**:
  - **FR-1 — Create path**: when the PAT ladder answers the platform tier or nothing, agent creation asks `resolve_github_token`; a provider answer is tier `app`. That token reads `template.yaml`, validates repo and ref access, runs the push probe, fetches the bundled avatar and stages a copy-mode snapshot. It is never baked into the container (the agent gets the broker flag, 11.21) and never persisted. A covered repo whose token cannot be produced within 20 seconds fails the create with 503 `GITHUB_APP_TOKEN_UNAVAILABLE`; the platform PAT is not tried. An app-tier read that fails does not walk the PAT candidates or the credential-free path. An app-tier create without an agent key fails with 503 `GITHUB_APP_AGENT_KEY_MISSING` and bakes nothing. Fork-to-own creates do not consult the provider.
  - **FR-2 — Working branch**: for tier `app` the `GET /user` ownership rule does not apply (installation tokens get 403 there). A working branch is granted when the installation holds `contents: write`, no other agent is bound to the repo, the repo is not a catalog template, and the push probe succeeds. Each other case is pull-only with a named reason that never names another agent. An explicit `source_mode=false` through the app on a catalog template or a repo another agent uses is refused with 400 `GITHUB_APP_SHARED_REPO`; on a repo the installation cannot write to it is refused with 400 `GITHUB_APP_NO_WRITE`. A write check that fails or takes over 20 seconds gives pull-only with its own reason, or 503 `GITHUB_APP_TOKEN_UNAVAILABLE` for the explicit request. A provider that reports no permissions is decided by the push probe. After the config row is inserted a working-branch create looks for other agents on the repo again, and refuses with 409 `GITHUB_APP_SHARED_REPO` when it finds one (a retry is pull-only if the other agent now uses the repo), so two creates at once never both get a working branch. A soft-deleted agent counts as bound until it is purged.
  - **FR-3 — Installation grant**: `RepoToken.permissions` and `RepoToken.repository_selection` describe the installation, read from its lookup. The mint response describes the narrowed token and is not used for classification. The provider mints at most what the installation grants, so a read-only installation mints `contents: read`.
  - **FR-4 — No-PAT installs**: `wants_broker(no_pat_configured=True)` puts a covered repo in broker mode when no per-agent and no platform PAT exists. Creation, the recreate matcher and the env writer pass it. On the config-drift path a broker answer passes the never-introduce guard, so the `/git/initialize` row shape converges in one start.
  - **FR-5 — Token scope by mode**: `GET /api/agents/{name}/git/token` requests `contents: read, metadata: read` for a pull-only agent and the provider default for a working-branch agent.
  - **FR-6 — Leaving broker mode**: a working-branch agent created on tier `app` (its row is marked `agent_git_config.via_token_provider`) whose repo stops being covered does not receive the platform PAT; it comes up without a credential. When the repo is covered again, the next start puts it back in broker mode, on an install with a platform PAT too. A platform PAT rotation skips it (reported as `skipped_app_working_branch`), and a running agent whose git config cannot be read is reported as failed and gets nothing. This holds on a recreate and on the rebuild-from-nothing path; on the rebuild, unknown coverage gets the broker. Every other working-branch row (legacy, `/git/initialize`, an explicit `source_mode=false` on the platform PAT) gets its PAT back when its repo stops being covered, as a pull-only agent does (11.21 FR-4). A per-agent PAT is always used.
  - **FR-7 — Skills library**: a github.com source the provider covers is cloned with a read-only provider token; a covered source whose token cannot be produced fails that source with no PAT fallback. `github_token_provider.token_for_repo_blocking` is the bridge for this synchronous worker-thread sweep; it raises on a thread with a running loop and is bounded at 10 seconds.
  - **FR-8 — PAT-only flows**: fork-to-own and bind-to-own-repo keep `FORK_PAT_REQUIRED`; with a provider registered the message says the app cannot act as the person. `POST /api/agents/{name}/git/initialize` with no PAT and a provider registered answers 400 `GITHUB_PAT_REQUIRED`: the flow seeds a long-lived token into the container and may create a repository, and installation tokens can do neither. A tokenless refusal adds that the app is not installed on the repository. These messages apply only when `github_token_provider.is_configured()` (a registered provider whose own check says it is set up: entitled and credentials stored). A provider without an `is_configured` method counts as not configured.
  - **FR-9 — Not covered here**: catalog metadata reads (`template_service._get_cached_metadata_result`, `_fetch_all_metadata`) stay on the platform PAT. Organization repository creation with an installation token is not supported.
  - **FR-10 — Selected repositories only**: the repositories picked in the installation on GitHub are the list creators may build agents from; a creator's own GitHub access is not checked. A create (clone or copy) that resolves to tier `app` on an installation whose `repository_selection` is `all` is refused with 400 `GITHUB_APP_ALL_REPOSITORIES` before any read, and the platform PAT is not tried. The installation lookup is cached for about 5 minutes, so a change on GitHub takes that long to apply. Running agents keep their one-repository tokens. A creator's own token outranks the app and is not affected. A provider that reports no selection, or a grant that is gone by the second read, is not used for the create: the create gets the PAT ladder's answer, as on an install with no provider, so the allowlist is never skipped. The refusal comes before the platform PAT, so on an all-repositories installation it also covers pull-only creates and creates from public repositories: only a creator's own token can create an agent there.
- **Tests**: `tests/unit/test_ent1279_backend_app_mode.py`, `tests/unit/test_1484_create_agent_characterization.py` (ent#1279 section), `tests/unit/test_ent109_git_env_seam.py::TestBrokerMode`
- **GitHub Issue**: abilityai/trinity-enterprise#1279

---

### 11.23 Conversations and Untracked Files Stay on the Agent (trinity-enterprise#1845)
- **Status**: ✅ Implemented (2026-12-23)
- **Problem**: the agent's home is its repository. Git sync committed every conversation the Gemini CLI stores under `.gemini/tmp/`. Taking such a file out of Git could delete it: when the remote had moved, the next rebase removed the live copy.
- **Rules**:
  - No sync commits a conversation a runtime stores in the home: the managed rules cover the Gemini CLI, Codex and Claude Code. They sit in the protected floor, so an agent's own `!` line cannot bring a conversation back; of `.claude/projects/` only the `.jsonl` files do, so an owner can choose to sync the memory notes. Authored files (`GEMINI.md`, `.gemini/commands/`, skills) keep syncing. The Gemini CLI's login and token files join the protected floor.
  - Codex's login files in the CLI's default folder, `.codex/auth.json` (the Codex login) and `.codex/.credentials.json` (the tokens of MCP servers signed in from Codex), are in the protected floor too (trinity-enterprise#1901), so no `!` line in the repository's top-level `.gitignore` brings them back; the platform keeps a Codex agent's login files in `CODEX_HOME` (`~/.tmp/codex`). Committed copies are untracked at the next start of an auto-sync agent, on every image, and at the next Push; the files on the agent are unchanged. A start and a Push report a removal only when the files left the index, and log one that failed; a Push that failed in part reports what left. Both also take out a login file that carries Git's skip-worktree flag; a Push does so for every ignored file on an image with the untracked-file guard. The owner's notice names them however many others a Push takes out, says that copies are still in the history and what to replace for each file, and never advises adding them back. What people write there (`config.toml`, `prompts/`) keeps syncing. The list is `personal_files._CODEX_LOGINS`.
  - Conversations already committed are untracked at the next start of an auto-sync agent and at the next Push. The files stay on the agent, and the owner's notice says that earlier copies remain in the history.
  - A file taken out of Git survives every pull, rebase and reset the platform runs, with its latest content, and is not tracked again. If it cannot be protected, the operation does not run. A file the repository itself ships is never removed from it; the agent's differing copy is set aside in the owner-only `.trinity/backup/kept-files/`.
  - No sync commit adds one of Codex's two login files, whatever the ignore rules say (trinity-enterprise#1901): auto-sync, Push, the reset that keeps the agent's state, and the first commit made when Git sync is set up take them out of the index after staging, and if that fails there is no commit. A rebase or a merge can still carry a copy the remote already had, until the next sync commit takes it out. A committed copy taken out this way by the agent server is logged in the agent's log.
  - Once a login file is out of the index, a sync, a pull or a reset does not replace the agent's own copy with a file the repository has at that path. Two limits. A login file that is still tracked is treated as any tracked file: a pull that brings its deletion deletes it, and a reset puts the committed copy back. An ignored one is lost when the repository gains a file or a link named `.codex`, or a folder at the login file's path.
  - When the repository changes its own copy of a login file after the agent took it out, syncs or pulls stop at the conflict and do not recover by themselves. The way out is to delete the login file from the repository ([git-sync-health.md](../feature-flows/git-sync-health.md) §1c).
  - On an image that cannot protect such a file, a start or a Push freezes tracked conversations and documents instead: the repository keeps the old copy, no new turn is committed. A live file with new content survives every sync operation; one without follows the repository, as any tracked file does. The first start or Push on an image with the guard lifts the freeze and untracks them.
  - When the repository changes or deletes a frozen file that has new content, Git refuses the update. Push, Pull, the sync health reading and the owner's alert then say in one sentence what happened, that the agent's copy is safe, and what to do; never Git's own error.
  - A hard reset does not turn an ignored file into one that is deleted or committed, whatever ignore list it brings back.
  - Every conversation path in the Files policy has an ignore rule (pinned by a test).
- **Stated limits**: on an image without the guard, committed copies stay in the repository's current files until the image is updated, a change to one of them in the repository stops that agent's sync, if the live file has new content, until someone deletes the file there and updates the image, and a deletion there also deletes a live file without new content (it stays in the history); copies already pushed stay in the history; a running auto-sync agent gets the rules at its next Push or start; a Git command the agent runs itself is not guarded; an explicit `!rule` in the restored `.gitignore` is honoured.
- **Flow**: `docs/memory/feature-flows/git-sync-health.md` §1b-2

---

### 11.24 The Platform's Own Git Runs No Repository Hook (trinity-enterprise#1770)
- **Status**: ✅ Implemented
- **Priority**: P1
- **Description**: Git that Trinity runs inside an agent on the agent's behalf runs no git hook, wherever the repository's configuration points (`.git/hooks`, a `core.hooksPath` folder, husky's `.husky/_`, the pre-commit framework's hook). Every platform git call that can run a hook carries `core.hooksPath=/dev/null` as a command-line option, or as `GIT_CONFIG_PARAMETERS` in the exec's own environment; either outranks every config file (an included one too) and the environment the call inherits. Platform calls that touch no ref and no index (reads such as `rev-parse`, `ls-files`, `remote get-url`) run no hook and do not carry it. A guard test fails when a platform git call that can run a hook is added without it.
- **Requirements**:
  - **FR-1 — Which calls**: the agent server's git (the auto-sync cycle, the scheduled pull, git status, Sync, Pull, reset-to-main, the maintenance pass), `startup.sh`'s clone, fetch, checkout and push at container start, and the git the backend runs in the container (enabling GitHub sync, the bind-to-your-repository push, the Push and start untrack sweeps and their freeze of people's files (11.23), untracking injected skills, a script playbook's commit read).
  - **FR-2 — Which hooks run during platform syncs**: none. Not the repository's `.git/hooks`, not a `core.hooksPath` folder, not husky's, not the pre-commit framework's, not a git-lfs hook. Lint, commit-msg checks, pre-push tests and post-merge installs the owner set up do not run on a platform sync, commit, pull or push.
  - **FR-3 — Git in a turn is unchanged**: the setting rides each platform git command only. The agent server's environment does not carry it, so git the agent runs in a turn (and git an owner runs in the terminal) runs the repository's hooks as before.
  - **FR-4 — Owner tier as before**: `.git/**` (hooks and config included), `~/.gitconfig` and `.config/git/**` stay owner tier in the Files policy.
- **Tests**: `tests/unit/test_ent1770_platform_git_no_hooks.py`, `tests/unit/test_ent1770_backend_git_no_hooks.py`, `tests/unit/test_ent1770_git_no_hooks_guard.py`
- **GitHub Issue**: abilityai/trinity-enterprise#1770
