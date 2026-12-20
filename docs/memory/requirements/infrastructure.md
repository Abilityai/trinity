# Requirements — Infrastructure, Platform Operations, CLI, Canary, Enterprise, Build Info

> Part of Trinity's requirements set. Index & write-path rule: [requirements.md](../requirements.md).

---

## 8. Infrastructure

### 8.1 Docker as Source of Truth
- **Status**: ✅ Implemented
- **Description**: No in-memory registry; query Docker directly with container labels

### 8.2 SQLite Data Persistence
- **Status**: ✅ Implemented
- **Description**: Users, ownership, API keys, chat sessions via bind mount

### 8.2a Automatic Database Backups (#2216)
- **Status**: ✅ Implemented (2026-08-16)
- **GitHub Issue**: #2216 (epic #1258 — First-run & self-host robustness)
- **Description**: The platform database gets automatic recovery points on every install, both backends, with zero operator setup. Before this, `scripts/deploy/backup-database.sh` shipped but nothing invoked it — and it was a workstation-side GCP pull doing a naive live `cp` (no journal sidecars, no writer quiescing, no PG arm, no retention). A real instance lost its entire DB to a single stray write over the SQLite header with no recovery point; the file was `sqlite3 .recover`-able but there was nothing to restore. The backup gap turns an ordinary human slip into total data loss — no code hardening addresses that; only recovery points do.
- **Requirements**:
  - **BKUP-001** (automatic, both backends, zero setup): `services/db_backup_service.py` runs a daily job (default **03:30 UTC** — before the 04:15 audit prune and 04:30 VACUUM, so a backup captures more data, and after the 03:00 log archival which touches a different volume) from the backend lifespan, the `db_vacuum_service` shape. SQLite arm: stdlib `sqlite3.Connection.backup()` (one-shot — a consistent snapshot as of backup start, standalone `.db`, no sidecars; correct in both DELETE and WAL journal modes — the live platform DB runs SQLite's default **DELETE** mode, verified on a live instance). PG arm: `pg_dump -Fc` subprocess; `postgresql-client-17` (major-pinned, #1823 rationale — the base image's Debian codename floats) is baked into `docker/backend/Dockerfile`. Default **ON**.
  - **BKUP-002** (never `cp` a live DB): the copy primitive is the online-backup API, never a file copy. A naive `cp` of a live SQLite file is the exact torn-page/hot-journal hazard the incident class rides on. The legacy scripts and the user-doc manual recipes are corrected to the safe primitive in the same change.
  - **BKUP-003** (destination + scope, stated honestly): artifacts land in `/data/backups/` (derived as `<db dir>/backups`, created `0700`), day-keyed `trinity-backup-YYYYMMDD.db` / `.dump` and `pre-migration-YYYYMMDD-HHMMSS.db`, plus `pre-update-YYYYMMDD-HHMMSS.dump` (the per-update PostgreSQL dump, UPD-005 — listed in `ARTIFACT_PATTERNS`, so one prune policy covers it). **Same-disk scope**: protects against the incident class (stray write, fat-fingered delete, bad migration) — NOT against disk loss. The scope is machine-readable (`scope: "same-disk"` in the status block); off-site is a flagged follow-up (the `ArchiveStorage` ABC is the ready seam). `.env`/`CREDENTIAL_ENCRYPTION_KEY`/Redis stay documented operator steps; agent workspaces are #1169's domain.
  - **BKUP-004** (retention, both directions bounded — the #1638 fail-safe direction INVERTS here): `backup_retention_days` joins the ops-settings retention model (`OPS_SETTINGS_DEFAULTS` = 14, `OPS_SETTINGS_VALIDATION` bounds **1**–3650 — `0` is deliberately INVALID: in the existing model `0` means "disable the sweep", which for backups means keep-forever = the #1871 disk-fill trap; disabling backups is the separate explicit `DB_BACKUP_ENABLED=false`), `RETENTION_OPS_KEYS` membership (⇒ `/ops/reset` skips it, generic `PUT /api/settings/{key}` 422-blocks it, writes only via the validated `PUT /api/settings/ops/config`). NOT in `COMMUNITY_FRESH_INSTALL_SEED` (floor-seeding means *fewer* days = the destructive direction here).
  - **BKUP-005** (floor — never zero recovery points): fixed `BACKUP_MIN_KEEP = 3`, a constant and deliberately NOT a knob (#1644: a control that must explain which way is safe is the wrong control). Prune never deletes the newest 3 artifacts regardless of age — a `backup_retention_days=1` slip keeps 3 recovery points. Pinned ≥ 2 by test.
  - **BKUP-006** (prune runs on EVERY scheduled attempt — success, failure, or space-skip): prune-only-after-success is a disk-full Catch-22 (disk fills → preflight skips the backup → prune never runs → lowering the window frees nothing). Safety is carried by prune's own bounds: the MIN_KEEP floor, the retention window (never prune-to-make-room below it), and a pattern scope (`trinity-backup-*.db`, `trinity-backup-*.dump`, `pre-migration-*.db` — never arbitrary files). A failed copy never enters the artifact namespace (verify-before-`os.replace`), so it cannot displace anything.
  - **BKUP-007** (inverted reader coercion): the generic ops-settings readers coerce garbage → `0` → "sweep disabled" — safe for row retention, catastrophic here (keep-forever). ONE shared reader (`effective_backup_retention_days()`) coerces unparseable/out-of-bounds → **default 14 + WARNING**; `GET /api/settings/retention` EXCLUDES the key from the generic `windows` map and reports it only inside the `backup` block via that reader, and the boot retention log special-cases it the same way — so no two surfaces can disagree about the effective value.
  - **BKUP-008** (free-space preflight): before every write, destination free space must be ≥ 1.2× the source size (SQLite: file + sidecar bytes; PG: `pg_database_size(current_database())` — `-Fc` compresses, so this over-estimates, the safe direction). Short → skip + WARNING + alarm; never die, and never prune-to-make-room. An unavailable estimate proceeds (the write itself fails loudly on ENOSPC).
  - **BKUP-009** (tmp hygiene): writes go to `<final>.tmp.<pid>` then atomic `os.replace`; a `finally:` unlinks the run's own tmp on any failure/timeout; each run sweeps `*.tmp.*` older than 24h (the SIGKILL-mid-copy crash window — an orphaned tmp is unbounded growth in a dir the pattern-scoped prune deliberately won't touch).
  - **BKUP-010** (double-fire safety, `--workers 2`): two independent fail-safe guards — day-keyed idempotence (today's artifact exists → skip, works with Redis down) and a fail-open Redis SETNX lease (`db_backup:running`, own-token compare-and-delete release, TTL derived comment-linked from the pg_dump timeout). The lease is **duplicate-I/O suppression, never a correctness boundary** — correctness is pid-suffixed tmps + atomic replace + day-keyed names + pattern-scoped prune; the worst concurrent-duplicate outcome is one clean loud ENOSPC while the sibling completes.
  - **BKUP-011** (PG conninfo handling): `pg_dump -Fc -d <conninfo>` receives the operator's `DATABASE_URL` with exactly two rewrites — the SQLAlchemy driver suffix normalized away (`postgresql+psycopg2://` → `postgresql://`) and the password stripped. Query params (`sslmode`, `sslrootcert`, `options`) pass through untouched — re-parsing into `-h/-p/-U` flags would silently drop the SSL params managed PG (RDS/Cloud SQL) mandates. Password travels ONLY via subprocess-env `PGPASSWORD`, never argv (world-readable /proc), never logged. Timeout → explicit `kill` → `wait()` reap → tmp unlink. A missing `pg_dump` binary (un-rebuilt image) fails loudly with a status + alarm naming the rebuild.
  - **BKUP-012** (boot-time pre-migration backup, SQLite arm only): inside `init_database()`'s `migration_lock` window, BEFORE the first migration pass, `db/backup_primitives.maybe_backup_before_migrations()` takes a safety copy when migrations are actually pending (`migration_health`). Fresh install → **silent** skip (INFO — a first boot must not emit a scary ERROR); corrupt DB → ERROR + best-effort status row, and the subsequent migration run raises the SAME exception fingerprint as before this feature (the incident's uvicorn-dies-at-import signature is provably unchanged by test). **Fail-open, never crash-loops boot** (`init_database` runs at import — the #1638 seed contract). PG deliberately excluded in v1 (Alembic DDL is transactional; flagged follow-up).
  - **BKUP-013** (failure is operator-visible, over TIME not just at the edge): (a) edge-triggered operator-queue alarm on the success→failure transition and on a no-space skip — one alarm per failure episode, re-armed by an intervening success; (b) a staleness re-alarm once `now − last_success` exceeds 3 days (≈3 missed dailies), re-fired at most weekly from the last reading that landed — silence over time is also a failure. After a person ends either alarm, re-reads of the same episode are snoozed for 7 days (each reading carries `last_success_at`, a material key), and a failure after a newer success files at once (a staleness after one is not snoozed but keeps the weekly gate); a snoozed stale re-alarm is not stamped, so the daily check files it again on the first run after the snooze lapses. Alarms are platform-created (`platform_alerts.observe`, bypassing the #1632 agent-ingestion caps by construction; since #3254 two subjects keyed by the backup directory, `db_backup_failure` for (a) and `db_backup_stale` for (b), each ended by the platform on the next `ok`), hosted on sentinel `_db-backup` (uncreatable — `sanitize_agent_name` strips the leading `_`), id prefix `db-backup-` registered in `_RESERVED_ID_PREFIXES` (else an agent could pre-create and, via `on_conflict_do_nothing`, silence its own backup-failure alarm), and the sentinel excluded from canary L-03's orphan scan (sentinel tuple, service↔canary parity-tested). Alarm context carries status/paths/sizes only — never row data (canary G-04 rule).
  - **BKUP-014** (status readable without shell): durable `system_settings` keys (`db_backup_last_status` ∈ `ok|failed|skipped_no_space` (a disabled job writes nothing — the status block's separate `enabled` field carries that), `db_backup_last_success_at`, `db_backup_last_error`, `db_backup_last_path`, `db_backup_last_size_bytes`, `db_backup_last_duration_ms`, `db_backup_last_trigger` ∈ `scheduled|boot_pre_migration`) written by the job and the boot hook (in-process state is invisible to the other uvicorn worker — ent#236 lesson). Surfaced as a `backup` block on the existing admin-only `GET /api/settings/retention` (no new endpoint, no new auth surface): last-run keys + live dir listing (count, total bytes, newest artifact age) + `enabled` + `retention_days` + `min_keep` + `stale` + `scope`.
  - **BKUP-015** (restore documented AND exercised): `docs/user-docs/guides/deploying/backup-and-restore.md` rewritten (automatic backups, safe manual primitive, restore incl. stale `-wal`/`-shm`/`-journal` removal beside the restored file, PG `pg_restore -Fc` into an empty DB services-stopped, both writers — backend AND scheduler — stopped first); the incident is replayed by test: seed → backup → overwrite the source header with the literal `HTTP/1.1 200 OK` bytes → restore from the artifact → row counts equal.
  - **BKUP-016** (default ON, documented disable): `DB_BACKUP_ENABLED` default `true` — read through ONE helper (`backup_primitives.backup_enabled_from_env`) by BOTH producers, so `false` disables the nightly job AND the boot pre-migration copy (the prune lives only in the job's tail; a boot hook that ignored the knob would write one un-pruned full-DB copy per upgrade forever — the #1871 class in the one configuration where the operator opted out); `DB_BACKUP_HOUR`/`DB_BACKUP_MINUTE`/`DB_BACKUP_PG_DUMP_TIMEOUT_SECONDS` env-tunable. All forwarded in **BOTH** compose files (the #1486/#1488 inert-knob class — the backend service uses explicit env lists, no `env_file`) + documented in `.env.example`. Malformed hour/minute fall back to defaults with a WARNING instead of crashing at import.
- **Explicit non-goals (flagged, not filed)**: off-site destinations (ArchiveStorage seam), PG boot-time backup, compression, manual backup-now endpoint, WAL migration, the pre-existing unforwarded `DB_VACUUM_*`/`AUDIT_RETENTION_*` env knobs.
- **Tests**: `tests/unit/test_2216_backup_primitives.py`, `test_2216_db_backup_service.py`, `test_2216_boot_pre_migration_backup.py`, `test_2216_backup_restore_roundtrip.py`, `test_2216_backup_observability.py`
- **Docs**: [database-backup.md](../feature-flows/database-backup.md); cross-ref §12.10 (retention model)

### 8.3 Redis for Secrets
- **Status**: ✅ Implemented
- **Description**: Credential storage, OAuth state with AOF persistence

### 8.4 Audit Logging
- **Status**: ✅ Implemented
- **Description**: Security event tracking via Vector log aggregation

### 8.5 Container Security
- **Status**: ✅ Implemented (Updated 2026-03-26)
- **Description**: Non-root execution, CAP_DROP ALL, isolated network, base image allowlist
- **Key Features**: Optional full capabilities mode for containers needing system access, base image allowlist validation (SEC-172)
- **Base Image Allowlist** (SEC-172): Agent creation validates `base_image` against configurable allowlist (`base_image_allowlist` system setting, default `["trinity-agent-base:*"]`). Blocks arbitrary Docker image pulls that could access internal network services. Returns HTTP 403 for disallowed images.

### 8.5b Base-Image Adoption Semantics (#1809, #1816)
- **Status**: ✅ Implemented (2026-07-28)
- **GitHub Issues**: #1809 (regular agents), #1816 (`trinity-system`)
- **Description**: A rebuilt `trinity-agent-base:latest` must be adopted by existing agent containers, which stay pinned to the image **id** they were created from. Adoption happens only at a **cold boundary**.
- **Requirements**:
  - **ADOPT-001**: An agent container whose own `Config.Image` tag no longer resolves to the image id it runs is recreated on its next **cold** start (`check_base_image_matches`, the lazy ninth predicate). Fail-open: any unreadable state skips the evaluation and logs a WARNING.
  - **ADOPT-002**: A **running** agent is never image-recreated. A start of a running agent is a load-bearing idempotent no-op (MCP ensure-running, the SUB-003 auto-switch restart, `restart_system`); image drift is armed fleet-wide by any `build-base-image.sh` run and must never turn it into a container kill. Ephemeral ghosts are excluded outright (volume-less by design).
  - **ADOPT-003** (`trinity-system`): the platform orchestrator adopts at the same cold boundary — backend boot with the container **stopped**, or an explicit `POST /api/system-agent/restart`. `ensure_deployed`'s running branch is **read-only**: it reports `base_image_state` ∈ `stale | current | unknown` and raises an edge-triggered operator-queue alarm on `stale` only (never on `unknown` — a fail-open probe must not manufacture an alert).
  - **ADOPT-004** (AC2, structural): **no** code path may replace the container of a *running* `trinity-system` without an explicit operator stop. Enforced in `start_agent_internal` as an `is_system AND was_already_running` gate over the whole `needs_recreation` block — deliberately independent of predicate count — returning `recreate_deferred: "system_agent_running"` rather than silently doing nothing.
  - **ADOPT-005** (convergence invariant): the container produced by `_create_system_agent` and the container produced by `recreate_container_with_updated_config` must both leave **all eight** config predicates `True`. A permanently-false predicate is an ADOPT-004 hole by construction, because a config-drift recreate resolves the image from a *tag* and is therefore also an image adoption.
  - **ADOPT-006** (rebuild fences): `recreate_missing_container` — the #1559 soft-delete recovery rebuild — **refuses** `trinity-system` with a 409. It reconstructs a regular agent and would irreversibly downgrade the orchestrator (deactivates the **system-scoped** MCP key and mints an agent-scoped replacement, drops `trinity.is-system` and the `/template` bind, arms the scope-403 `TRINITY_BACKEND_URL`; since #2541 the restart policy is no longer among the losses — the rebuild goes through the shared tail, which bakes `unless-stopped` unconditionally). `ensure_deployed`'s create branch is the only supported rebuild. Reachable because `ensure_deployed` runs per uvicorn worker with no leader lock — the race itself is #1817.
  - **ADOPT-007** (operator remedy is human-only): `POST /api/system-agent/restart` and `/reinitialize` require an admin **and** a human principal (`reject_agent_principal`). `assert_admin` alone lets an agent-scoped key through on a default admin-owned install, and #1816 turns `/restart` into a container replacement.
- **Tests**: `tests/unit/test_1809_image_drift_recreate.py`, `tests/unit/test_1816_system_agent_convergence.py`, `tests/unit/test_1816_system_agent_adoption.py`
- **Docs**: [internal-system-agent.md](../feature-flows/internal-system-agent.md) → Base-image adoption; [agent-lifecycle.md](../feature-flows/agent-lifecycle.md)

### 8.5c Container Log Rotation (#1871)
- **Status**: ✅ Implemented (2026-07-29)
- **GitHub Issue**: #1871
- **Description**: Docker's `json-file` driver ships with **no** `max-size` and **no** `max-file`, so every platform and agent container log grew without bound under `/var/lib/docker/containers/`. Nothing fails while it happens; then the Docker data root reaches 100%, dockerd can no longer parse its own logs, and the entire fleet wedges at once (2026-07-27 incident). Trinity's existing retention (`log_archive_service`, `LOG_RETENTION_DAYS`) governs only Vector's aggregate copy at `/data/logs` — the raw Docker copy had no owner.
- **Requirements**:
  - **LOG-001** (platform services): every service in **both** `docker-compose.yml` and `docker-compose.prod.yml` carries a bounded `logging:` block, sourced from one shared `x-logging` anchor so the two files cannot drift. Operator-tunable via `CONTAINER_LOG_MAX_SIZE` / `CONTAINER_LOG_MAX_FILE`.
  - **LOG-002** (agent containers): compose's `logging:` **cannot** reach agent containers — they are created through the Docker SDK, not compose. `AGENT_LOG_CONFIG` (`services/agent_service/capabilities.py`) is the agent-side half, defined once and imported by all three agent-container create sites beside `AGENT_TMPFS_MOUNT`. Operator-tunable via `AGENT_LOG_MAX_SIZE` / `AGENT_LOG_MAX_FILE`.
  - **LOG-003** (fail-safe in **both** directions): a malformed value falls back to the bounded default, **and so does a well-formed but out-of-range one** (>`1g` per file, >`10` files, or zero). A format-only check is insufficient: `1000g` parses cleanly while effectively removing the cap — the exact failure this control exists to prevent, so magnitude is bounded too. A typo must never silently disable rotation (same principle as #1638).
  - **LOG-004** (discoverability): an *explicitly set* value that is rejected logs a `WARNING` naming the variable, the rejected value and the applied default; an **unset** variable is the normal case and stays silent. A silently-ignored knob is the #1039 inert-by-obscurity class.
  - **LOG-005** (apply semantics): `log_config` is **creation-time**, like the tmpfs spec. Platform services adopt on the next `docker compose up`; existing agents adopt on **recreate**, not on a plain restart. Capping does not shrink logs already on disk — reclaiming those on deployed instances is ops-tooling follow-up, out of scope here.
  - **LOG-006** (drift guard): a CI guard fails when a **new** durable-container create site ships without `log_config`, closing the `learnings.md` (2026-07-10) "the create path is never one call site" class. Ephemeral `remove=True` helpers are exempt — Docker deletes their log with the container.
- **Non-goal**: a host-level `/etc/docker/daemon.json`. That belongs to ops provisioning and is defense-in-depth; this makes Trinity correct regardless of host configuration.
- **Tests**: `tests/unit/test_1871_container_log_rotation.py`, `tests/unit/test_1871_log_config_parity.py`
- **Docs**: [container-capabilities.md](../feature-flows/container-capabilities.md) → Container Log Rotation; [vector-logging.md](../feature-flows/vector-logging.md) → Interaction with Docker Log Rotation

### 8.5d Container Restart Policy (#2541)
- **Status**: ✅ Implemented (2026-09-07)
- **GitHub Issue**: #2541 (second occurrence; the first, 2026-07-23, was mitigated by hand and never landed as code)
- **Description**: Docker's default restart policy is `no`, so a container created without an explicit `restart_policy` stays `Exited` after a host reboot or a daemon restart until somebody starts it by hand. `system_agent_service.py` set `unless-stopped` for `trinity-system` alone; every other agent container was born `no`. An unplanned host power-off on 2026-09-04 brought back 11 of 19 agents — exactly the cohort a manual `docker update` had patched after the first occurrence — and left the other 8, `marshal` (the fleet conductor) among them, dead for ~42 hours: 48 failed dispatches, ~168 lost `fleet-poll` runs, 17 schedules dark. This is the same shape as 8.5c: a container-config property missing from the create sites, with a platform half owned by compose and an agent half owned by the Docker SDK.
- **Requirements**:
  - **RESTART-001** (agent containers): every **durable** agent container is born with `restart_policy=AGENT_RESTART_POLICY` (`services/agent_service/capabilities.py`), defined once beside `AGENT_TMPFS_MOUNT` / `AGENT_LOG_CONFIG` and imported by all three create sites (`crud.py` create, `lifecycle.py`'s shared recreate tail, `system_agent_service.py`). Deliberately **not** operator-tunable, unlike its two siblings: this is a safety floor, not a policy dial, and `always` must not be reachable through a typo (the #1638 lesson). Ephemeral `remove=True` helpers must **never** carry one — see RESTART-004.
  - **RESTART-002** (`unless-stopped`, never `always`): Trinity stops agents through `container.stop()` (`docker_utils.container_stop`, and the Operating Room fast path `routers/ops.py::_stop_agent_container`), which sets Docker's manual-stop flag; `unless-stopped` honours it, so a deliberately quarantined or emergency-stopped agent stays down across a host reboot. `always` would resurrect it. This is a safety property, not an availability preference. **Qualified**: the flag is set only when the stop *succeeds*, so a stop that FAILS now leaves the agent durably running against operator intent, where before it was at least mortal (it died at the next reboot). Two paths tolerate a failed stop, and the second is the sharper one: `_restore_stopped_state` (`lifecycle.py`, #2092) logs at ERROR and continues, and `POST /api/ops/emergency-stop` — the quarantine surface this requirement exists for — catches per agent and returns `{"result": "error"}` for the ones that did not stop. An emergency stop is therefore only as durable as its per-agent success: **re-check the response, and re-issue for any agent not reported `stopped`.**
  - **RESTART-003** (apply semantics): `restart_policy` is **creation-time**, like `log_config` and the tmpfs spec. It is re-baked **unconditionally** on the shared recreate tail, so an existing agent adopts on **recreate** (config change, base-image adoption, `POST /api/ops/fleet/restart`, #1559 recovery rebuild) — never on a plain restart. The unconditional bake replaces #1816's carry-forward: carrying the old container's policy forward is faithful, and therefore carries `no` forward forever. Every sibling property at that call site (`cap_drop`, `cap_add`, `security_opt`, `tmpfs`, `log_config`, `network`, `mem_limit`, `nano_cpus`) is already re-baked unconditionally; the restart policy was the sole exception and that asymmetry *was* the bug. #1816's intent — `trinity-system` must not lose `unless-stopped` on recreate — is served strictly better, as a fleet-wide guarantee rather than a carry-forward.
  - **RESTART-004** (drift guard, both directions): a CI guard fails when a **new** durable-container create site ships without the constant, closing the `learnings.md` (2026-07-10) "the create path is never one call site" class for a second property. It pins the **value** (`ast.Name("AGENT_RESTART_POLICY")`), not merely the presence of the kwarg, because `{"Name": "always"}` at a future site would pass a presence check while breaking RESTART-002 outright. The **reverse** direction is equally load-bearing: a `remove=True` helper that carries a restart policy is an offender. Trinity's transient helpers are all non-detached, where docker-py never sets `auto_remove` — so the daemon *accepts* the create, the helper exits, the policy restarts it, and the client-side `remove()` 409s, leaving a forever-restarting orphan (reproduced against a live daemon).
  - **RESTART-005** (status normalization): `restarting` becomes a reachable Docker state for every agent — most visibly as the transient state during the very reboot recovery this ships. Both normalizers in `docker_service.py` (`get_agent_status_from_container` and the inline copy in the list-all fast path) map it to `stopped`, matching the third mapping `agent_container_states`. Without this the frontend's exact-equality filters (`stores/agents.js`) put a restarting agent in **neither** `runningAgents` nor `stoppedAgents` — a loud failure rendered invisible.
  - **RESTART-006** (two dormant alert paths go live): Docker increments `RestartCount` only under a restart policy, so `monitoring_service`'s `High restart count (N)` health issue and its `alert_high_restart_count` operator alert have effectively never fired for a regular agent. Both become live fleet-wide. That is desirable — it is the detection that makes a crash loop visible instead of silently re-running ~667 lines of clone / credential-injection / plugin-install per retry — but it is a surface no operator has seen before.
  - **RESTART-007** (network recreation changes character): recreating `trinity-agent-network` (any `docker compose down`, as opposed to `stop.sh`'s `stop`) gives it a new id, and pre-existing agent containers then fail `docker start` with `network … not found`. Today that bites exactly one container, `trinity-system`. After this it bites **every** agent, and *automatically* — dockerd retries in a backoff loop rather than failing once, loudly. Combined with RESTART-005 the fleet reads quiescent while dockerd churns. Remedy and the standing rule (never `docker compose down` on a Trinity host) are in the migration runbook.
  - **RESTART-008** (platform services): every long-lived service in **all three** compose files (`docker-compose.yml`, `docker-compose.prod.yml`, `docker-compose.hosted.yml`) declares `restart: unless-stopped`; one-shot `*-init` services declare `restart: "no"` deliberately. The base file — the one `start.sh` uses without `--hosted`, i.e. the README quickstart and the source install — was missing it on `backend`, `frontend` and `redis` while the other two files were correct, so a self-hosted Trinity's own control plane did not survive a host reboot either. Compose's `restart:` **cannot** reach agent containers (they are created through the Docker SDK, not compose) — the split mirrors LOG-001 / LOG-002 exactly.
- **Explicitly NOT covered** (so the next incident is recognised as a *different* gap, not a third occurrence of this one): a container that was **removed** — only `recreate_missing_container` rebuilds it, and it is reached solely from `start_agent_internal`, never autonomously; and a container that **runs but whose agent is wedged**. Docker's restart policy is not a desired-state reconciler; after this change it is merely Trinity's only convergence mechanism for "the process or the host died". A daemon-driven restart also bypasses the `start_agent_internal` ladder (nine drift predicates, MCP-key healing, readiness wait, credential / skill / read-only-hook injection), so a config-drifted agent returns on its stale config instead of staying down until a start recreates it — the right trade for a reboot, and `POST /api/ops/fleet/restart` is the existing remedy.
- **Existing fleet**: creation-time means already-running containers keep `no` until they are recreated. The create-path fix **closes the population** — after this the set of `restart=no` containers is finite and can never grow — so a one-shot operator sweep (`docker update --restart unless-stopped`, verified not to start a stopped container) is genuinely one-shot: [AGENT_RESTART_POLICY_2026-09.md](../../migrations/AGENT_RESTART_POLICY_2026-09.md).
- **Tests**: `tests/unit/test_2541_restart_policy_parity.py`, `tests/unit/test_2541_restart_policy_effects.py`, `tests/unit/test_1484_create_agent_characterization.py`, `tests/unit/test_1816_system_agent_adoption.py`
- **Docs**: [container-capabilities.md](../feature-flows/container-capabilities.md) → Container Restart Policy; [agent-lifecycle.md](../feature-flows/agent-lifecycle.md); [AGENT_RESTART_POLICY_2026-09.md](../../migrations/AGENT_RESTART_POLICY_2026-09.md)

### 8.5e Template Setup Hook and Scratch Space at Boot (#4002)
- **Status**: ✅ Implemented
- **Description**: `startup.sh` runs `~/.trinity/setup.sh` after the agent server starts, so the orphan sweep is live during the install.
- **Key Features**:
  - The sweep allowlist protects the exact cmdline `bash /home/developer/.trinity/setup.sh` and its descendant tree (`_PLATFORM_TREE_PATTERNS`, `orphan_allowlist.py`), with no user allow file. Leftovers reparent to PID 1 after it exits and are reaped.
  - The default `TMPDIR` (`/home/developer/.tmp`, #1098) is emptied at every boot, before anything uses it, except `codex/`: that is the default `CODEX_HOME`, which holds a ChatGPT-plan `codex login` and the Codex thread store. A custom `TMPDIR` is not touched.
  - `startup.sh` writes `~/.trinity/setup-status.json` (`exit_code`, `started_at`, `finished_at`) after the hook and removes it when there is no hook. Compatibility check **F-014** (SOFT) fails on a non-zero exit and skips when the file is absent.
- **Tests**: `tests/unit/test_4002_setup_hook_tmpdir.py`

### 8.5a SSRF Prevention — Skills Library URL Validation (SEC-179)
- **Status**: ✅ Implemented (2026-03-27)
- **GitHub Issue**: #179
- **Description**: Skills library URL validated against strict github.com allowlist to prevent SSRF leading to DoS (pentest finding 3.2.2, CVSS 6.7)
- **Key Features**: Hostname must be exactly `github.com`, HTTPS enforced, DNS resolution checked against private/internal IP ranges, validation at both write time (`PUT /api/settings/skills_library_url`) and sync time (`POST /api/skills/library/sync`)
- **Tests**: `tests/unit/test_ssrf_skills_library.py` — 28 tests

### 8.6 GCP Production Deployment
- **Status**: ✅ Implemented
- **Description**: SSL/TLS via Let's Encrypt, nginx reverse proxy

### 8.7 Vector Log Aggregation
- **Status**: ✅ Implemented (2025-12-31)
- **Description**: Centralized log aggregation via Vector replacing audit-logger
- **Key Features**: Docker socket capture, VRL transforms, platform.json/agents.json output
- **Flow**: `docs/memory/feature-flows/vector-logging.md`

### 8.8 Frontend E2E Test Infrastructure
- **Status**: ✅ Implemented (2026-04-29)
- **Description**: Playwright-based smoke test harness for the Trinity frontend, gated on the `ui` PR label in CI (#556)
- **Key Features**: Chromium-only smoke suite (dashboard, agents, operating room, templates), storage-state auth pattern (login once, reuse session), label-gated CI workflow (~5 min, opt-in), on-failure artifact upload (screenshots, videos, Trinity logs)

### 8.9 Prebuilt Images & Pull-Only Hosted Install (#2280)
- **Status**: 🟡 Partial (2026-08-24) — publish workflow, hosted compose, `start.sh --hosted`, TLS decision and docs landed; the cloud-init user-data example (AC4) lives in `trinity-ops-public` and is outstanding
- **GitHub Issue**: #2280 (epic #2332 — one-click hosted install); gates #2281 (DigitalOcean Marketplace), #2282 (Vultr), #2283 (Hostinger/Dokploy), #835 (Packer)
- **Description**: A fresh VM must come up serving Trinity in ~2 minutes with no on-box builds. Before this, `docker-compose.prod.yml` carried `build:` blocks and `start.sh` compiled `trinity-agent-base` on the host (Python + Node + Go + Claude Code, ~1.9 GB, 5-10 minutes) — which fails the "one click" bar for every marketplace channel and is rejected outright by managed hosts and template catalogues (Elestio, Dokploy, Coolify, Hostinger Docker Manager), all of which accept pull-only compose files only. This is the gate the whole hosting arc sits behind.
- **Requirements**:
  - **HOST-001** (published images, release-triggered): `.github/workflows/publish-images.yml` builds and pushes five images to GHCR under `ghcr.io/abilityai/` — `trinity-backend`, `trinity-frontend`, `trinity-scheduler`, `trinity-mcp-server` and **`trinity-agent-base`** — on every `v*` tag, plus `workflow_dispatch` for a smoke build. **It restores and saves no Actions cache** (`cache-mode: none`, no `type=gha` layer cache, `cache-binary: false` on setup-buildx; the same `cache-mode: none` is on `publish-cli.yml` and `publish-helper-mcp.yml`): a tag run can only restore its own tag's scope and the default branch's, so the layer cache gave 0 hits on releases, and the only entries it could import were ones something other than a release wrote (abilityai/trinity-enterprise#1125). **Every mutable/version tag is gated on `github.event_name == 'push'`**, so a dispatch publishes `sha-<short>` and nothing else. `github.ref` alone answers "is this a tag ref", not "is this a release" — a dispatch started from a tag (the natural way to smoke-test the workflow) carries `refs/tags/v0.9.0` too, and dispatching an OLD tag rebuilds at a new digest (the agent base bakes `Claude Code (latest)`, so the content genuinely differs), republishes `0.9.0`/`v0.9.0`/`0.9` over an immutable version, and walks `latest` **backwards** — silently downgrading every unpinned hosted install on its next `start.sh --hosted`. `flavor: latest=false` is required alongside the gate and is not decoration: the action's default `latest=auto` applies `latest` on any semver tag ref on its own, so gating only the explicit `type=raw` line would have been inert. Re-cutting a release is done by re-pushing the git tag, which fires `push` and takes the full set. Tags: `v0.9.0`, `0.9.0`, `0.9`, `latest`, `sha-<short>` — all for one digest. The **v-prefixed alias is deliberate**: `{{version}}` strips the leading `v`, so a release cut as git tag `v0.9.0` published only `0.9.0` while every doc and `start.sh`'s own pin warning told operators to set `v0.9.0` — a pull that fails `manifest unknown`, which `start.sh` treats as fatal with a message blaming the operator's spelling. The sha tag is a raw value computed from the checked-out HEAD, **not** `type=sha`: that resolves from `github.sha`, which on a `workflow_dispatch` with `ref:` is the dispatching branch's head rather than the tree being built. `GIT_BRANCH` is likewise taken from `inputs.ref || github.ref_name` — a dispatch of `ref: v0.9.0` from `dev` otherwise stamps `GIT_BRANCH=dev` into `GET /api/version` on the exact path meant for out-of-band smoke builds.
  - **HOST-002** (the published backend is OSS-only by construction): the publish checkout sets `submodules: false`, so `src/backend/enterprise` is empty in the build context. That is a structural property of the workflow, not a `.dockerignore` rule someone can edit — and `build-without-submodule.yml` already proves the OSS tree builds standalone.
  - **HOST-003** (build args are per image, not a shared block): only `docker/backend/Dockerfile` declares the six provenance ARGs (→ ENV → `GET /api/version`, #926/#958); `trinity-agent-base` takes `VERSION` alone (mirroring `scripts/deploy/build-base-image.sh`, its only other producer); the scheduler and mcp-server Dockerfiles declare none. Passing an undeclared `--build-arg` makes BuildKit warn on every build, which trains everyone to ignore the warnings that matter. The frontend deliberately takes **none**: every `VITE_*` var is statically inlined into the world-readable bundle at build time, so a published image may carry only values correct for *every* install — which is possible at all only because `VITE_API_URL` is inert (`api.js` uses `baseURL: ''` and nginx proxies same-origin; #722 is an explicit warning against wiring it up).
  - **HOST-004** (pull-only compose, generated not hand-written): `docker-compose.hosted.yml` is `docker-compose.prod.yml` with every `build:` block replaced by a GHCR `image:` and **nothing else changed** — same `.env` contract, same ports, volumes, networks and security posture. Image selection is `${TRINITY_IMAGE_TAG:-latest}`, so an operator pins a release without editing the file. **The pin is resolved from `.env`** (shell/CI value → `.env` → `latest`): `.env` is the only place an `--unattended` or marketplace install can persist config, and exporting an unconditional default instead — as this first shipped — silently beat the operator's own line, because compose gives the shell environment precedence over `.env`. The summary then reported `Currently pinned to: latest` as though they had chosen it.
  - **HOST-005** (the two compose files are CI-guarded, never trusted): `tests/unit/test_2280_hosted_compose_parity.py` fails the build when hosted and prod disagree on the service set, any third-party image pin, the top-level volumes/networks, or **any** per-service value — the service comparison is **wholesale** (`prod` minus `{build, image}` vs `hosted` minus `{image}`), not a key allowlist. It began as an 18-key list that omitted `profiles`, `env_file`, `logging`, `labels`, `deploy` and `stop_grace_period`; `profiles` is live today on `cloudflared`, so a prod change that profile-gated or un-gated a service would have drifted silently past the guard whose entire purpose is catching that. An allowlist watches only the keys someone remembered, and the drift that matters is the key nobody thought of. Two compose files describing one platform is exactly the shape of a bug this repo has shipped five times and named — `LOG_*` (#1039), the VoIP master switch (#1056), `AGENT_AUTH_SECRET` (#1707), the container log caps (#1871), and `ADMIN_USERNAME` (#2381, present in dev compose and absent from prod, so `ADMIN_USERNAME=root` silently kept provisioning `admin`). The guard compares the **raw** YAML, not `docker compose config` output: the raw form still holds the unexpanded `${VAR:-default}` strings, so a changed default is a diff, where the resolved form would silently agree whenever the local `.env` happens to match.
  - **HOST-006** (one install path, two image sources): hosted mode is the `--hosted` flag on `scripts/deploy/start.sh` (or `TRINITY_HOSTED=1`), **not** a second script. Secret generation, the `ADMIN_PASSWORD` contract #2381 made honest, `DOCKER_GID` detection, the serving health poll and the next-steps card are identical and shared; only the image source differs. A parallel installer script would be the HOST-005 bug class one layer up.
  - **HOST-007** (the agent base image is pulled and retagged, never a compose service): the backend creates agent containers through the Docker SDK from the literal local tag `trinity-agent-base:latest` (hardcoded in `services/agent_service/lifecycle.py`, allowlisted as `trinity-agent-base:*` by SEC-172), and compose cannot retag — so `start.sh --hosted` runs `docker pull ghcr.io/abilityai/trinity-agent-base:${TRINITY_IMAGE_TAG}` followed by `docker tag … trinity-agent-base:latest` before bringing the stack up. Retagging rather than repointing the reference keeps SEC-172's allowlist and the #1809/#1816 image-drift check untouched: both read the container's own `Config.Image`, which stays `trinity-agent-base:latest` either way. **A bare `docker compose -f docker-compose.hosted.yml up -d` starts a platform that cannot create a single agent**, and the failure surfaces later as a missing-image error at agent-create time rather than at install time — so the upgrade instruction is "re-run `start.sh --hosted`", never "pull".
  - **HOST-008** (hosted-mode side effects are suppressed, not left to no-op silently): an explicit `-f` disables compose's override **auto**-merge, so the Docker Desktop Vector log-source fix (#1432) is appended to the file list **by name** — forcing it off under `--hosted` (as this first shipped) meant a hosted install on any VM-backed runtime shipped the very `docker_logs` source #1432 exists to avoid, and Vector busy-loops and pegs the Docker VM. The `vector` service is byte-identical between the dev and hosted files, so the override merges cleanly onto either; the #926 git-provenance export is skipped too, since there is no `build:` block to consume it and re-exporting the local checkout's git state would be a claim about a build this host did not perform. The closing summary prints hosted-appropriate commands (every one carrying the explicit `-f`) and a pin warning when `TRINITY_IMAGE_TAG` is `latest`.
  - **HOST-009** (a failed pull is fatal, never a silent fallback to building): hosted mode exits non-zero with a named cause if the agent base image cannot be pulled. Falling back to a local build would reintroduce the 5-10 minute first boot the mode exists to avoid, on the install least able to absorb it.
  - **HOST-013** (`FRONTEND_PORT` is honoured, in prod as well as hosted): both files bind `${FRONTEND_PORT:-80}:8080`. It was hardcoded `"80:8080"` in prod and inherited that way — while `start.sh` offers `FRONTEND_PORT` as the remedy for a port conflict and prints the resulting URL in its summary, so an operator who set it got a suggestion that changed nothing and an access URL pointing at a port nothing listened on. Fixed in prod too rather than only in hosted: it is the same inert knob, and diverging the two files would defeat HOST-005.
  - **HOST-014** (the tunnel actually starts): `cloudflared` is profile-gated (`profiles: ["tunnel"]`), so a non-empty `TUNNEL_TOKEN` alone starts nothing. `start.sh --hosted` reads the token (shell → `.env`) and appends `--profile tunnel` when it is set — unambiguous intent, honoured. Documenting the flag instead was rejected: HOST-010 names the tunnel as the *default* posture for a public instance, and a default that silently no-ops leaves the instance in exactly the plain-HTTP-on-a-public-IPv4 state HOST-010 says to avoid. Every other invocation still needs `--profile tunnel` / `COMPOSE_PROFILES=tunnel` passed by hand, which `.env.example` and `docs/DEPLOYMENT.md` now say.
  - **HOST-015** (a dev → hosted conversion in place is refused, not silently emptied): the two stacks share a compose project name but not a `/data` source — `docker-compose.yml` mounts the named volume `trinity-data`, hosted binds `${TRINITY_DATA_PATH:-./trinity-data}`. So `--hosted` in a checkout that has been running the dev stack would come up on an **empty** database and migrate from zero while the real one sat untouched in the volume — with Redis, a named volume both files share, **not** reset, i.e. a half-migrated install carrying live session and lock state pointing at rows that no longer exist. `start.sh --hosted` detects the combination (no `trinity.db` at the bind path **and** a `<project>_trinity-data` volume present) and **exits** with the copy command. Refuse rather than warn: the failure is silent, and by the time it is noticed the fresh DB may already have been written to. `TRINITY_DATA_PATH` is the documented escape for a deliberate fresh start.
  - **HOST-016** (the compose file is honest about not being standalone): it is pull-only in the sense that it does not **build** — it still needs the repository checked out beside it. The backend mounts four `./config/*` directories, Vector and the OTel collector mount their configs, and `/data` is a relative bind mount; handed to a catalogue without the repo, Docker creates every one of those as an empty directory, so the local template catalog is empty and the ent#124 first-run seed finds no manifests — with no error at install time. The header states this rather than implying otherwise; packaging the config into the images so the file can travel alone is a follow-up.
  - **HOST-017** (the publish verification step must be able to run at all): the anonymous-pull check builds its reference in the shell body and **lowercases it**. This owner is literally `Abilityai` and a GHCR repository name must be lowercase, so docker rejects the mixed-case reference LOCALLY, before any network call (`repository name must be lowercase`) — the step would burn its five retries and fail on EVERY publish, reporting a perfectly public package as private and destroying the one signal it exists to give, while training everyone to ignore the warning that matters. The push itself is unaffected (`docker/metadata-action` lowercases its `images:` input; `start.sh` hardcodes `ghcr.io/abilityai/`); a hand-written reference has to do it itself.
  - **HOST-018** (`stop.sh` is hosted-aware, and stops rather than destroys): hosted mode passes an explicit `-f`, which disables compose's file auto-merge — so a bare `docker compose` in the checkout loads the DEV file. Same project name, so it acts on the same containers, but it knows nothing about `cloudflared`, which the dev file does not define: the tunnel keeps running and the instance stays **publicly reachable** after the script prints "All services stopped" — the same hazard HOST-014's `COMPOSE_PROFILES` persistence closes, re-entering through the one entry point that change did not touch. `stop.sh` reads the running stack's own `com.docker.compose.project.config_files` label (compose's record of the files that created the project, which cannot drift the way a marker file or a `trinity.db`-at-the-bind-path heuristic can) and adds the hosted `-f` when it names the hosted file; missing container or label degrades to the dev default. It also runs `stop`, not `down`: `down` removes the platform containers and tears down `trinity-agent-network`, which every agent container is attached to, and is the command `start.sh`'s own closing summary tells operators NOT to run in **both** branches — a script named `stop.sh` running the forbidden verb was a standing contradiction.
  - **HOST-010** (TLS on a bare VM — decided and documented): Trinity serves plain HTTP and terminates TLS **outside** the application; there is no HTTPS listener in any compose file and no auto-certificate step. Three supported postures, documented in `docs/DEPLOYMENT.md`: a **tunnel** (Cloudflare Tunnel — `cloudflared` is already a service, set `TUNNEL_TOKEN`; the default for a public instance, nothing to renew), a **private network** (Tailscale/WireGuard/VPC — what the managed fleet runs; HTTP over a WireGuard tunnel is encrypted transport and a finished posture, not a compromise), or an **operator-run reverse proxy** (Caddy/nginx + Let's Encrypt). Plain HTTP on a public IPv4 with none of the three is the one combination called out as unsafe. A provisioned DigitalOcean droplet — the 1-Click image (#2281) or the doc installer, both through `start.sh --provision` (PROV-012) — is the deliberate exception: it comes up on a bare public IP with no domain, so provisioning installs a host Caddy with a Let's Encrypt short-lived IP certificate plus on-demand TLS for the domain an admin later saves (PROV-015), and Trinity shows a provenance-gated first-run hardening guide (#2380) prompting for a real domain, then a Cloudflare Tunnel.
  - **HOST-011** (8 GB minimum, stated where the hosted path is documented): in `docker-compose.hosted.yml`'s own header, `docs/DEPLOYMENT.md` and `docs/AGENT_INSTALL_GUIDE.md` — and pinned by the parity test, so the floor cannot quietly drop out of the compose file. Below 8 GB the agent containers and platform services contend and turns start failing under load.
  - **HOST-012** (pull-only is the documented default *for servers*): `docs/DEPLOYMENT.md` gains a server-install section leading with `--hosted`, and `docs/AGENT_INSTALL_GUIDE.md` puts the hosted invocation first in Step 1 with the source build demoted to "a dev box, or a server with no registry access". Both instruct pinning `TRINITY_IMAGE_TAG` rather than riding `latest`.
  - **HOST-019** (`quickstart.sh` is an alias, never a second installer — #2528): the root-level `quickstart.sh` `exec`s `scripts/deploy/start.sh`, translating its own `--defaults` to `--unattended` and passing every other flag through. It had been a forked copy — its own `.env` seeding (missing the #589 Redis passwords and `AGENT_AUTH_SECRET`), its own hand-rolled `.env` reader (the #2390 class), and a bare `docker compose up -d` that predated the HOST-015 guard — so on a production host it booted the dev file over the prod bind mount, seeded a demo workspace into an empty named volume, and reported healthy. HOST-006's "one install path" was documented but had an unlinked exception sitting in the repo root; the exception is gone. Pinned statically (no `docker compose`, no `openssl rand`, no `cut -d'='` in the file) and behaviourally (a stub `start.sh` receives the translated argv).
  - **HOST-020** (the standalone compose files say so, and every supported file set renders in CI — #2528): `docker-compose.prod.yml` and `docker-compose.hosted.yml` are complete files, NOT overlays on `docker-compose.yml` — their `security_opt`/`group_add`/`cap_drop` entries ARE the hardening, restated because nothing else supplies it. Stacked on the dev file, Compose merges list keys by concatenation: ≥ 2.24 rejects the exact-duplicate items (`services.backend.group_add array items[0,1] must be unique`); older versions silently double the frontend `ports` (dev maps host→80 for Vite, prod host→8080 for unprivileged nginx) and a container with two host mappings for one port never joins its network. Both file headers now state the rule and name the wrong invocation; `docs/DEPLOYMENT.md` tabulates the six supported sets (dev, dev+override, prod, prod+enterprise, hosted, hosted+override) with where `/data` lives for each; and `container-security.yml` → `verify-compose-file-sets` renders each by its exact `-f` sequence, `--env-file /dev/null` so a runner's stray `.env` cannot mask a render that depends on a local value. Base + prod is deliberately absent from the CI list — rendering it would legitimise it — and `tests/unit/test_2528_compose_file_sets.py` pins the set list against the workflow text so the two cannot drift. The "fix" of deleting the duplicated blocks from prod is explicitly wrong: it strips the production hardening from the file that runs alone.
  - **HOST-021** (the data-switch guard names prod, and speaks when both stores exist — #2528): the bind mount is what BOTH prod and hosted write, so the HOST-015 reverse refusal is reached from a source-built production host as readily as from a hosted one. It used to assert "installed with `--hosted`" and offer only `--hosted` as the remedy — on a prod box that would have pulled GHCR images onto a host that builds its own. It now names both installs and prints each one's invocation (`docker compose -f docker-compose.prod.yml up -d` / `start.sh --hosted`), with the never-stack rule inline. A third state is covered: **both** stores present (the real DB in the bind mount, a freshly migrated-and-seeded one in the named volume — exactly what a wrong-file start leaves behind). Neither refusal fires there, each being written for a clean crossing, so a repeat of the same mistake was silent. It is a **warning, not a refusal**, by necessity: the copy-across remedy both refusals print leaves both stores in place, so refusing would block the operator who did what they were told. The warning says which store the stack is about to use and which it will ignore. The two #2390-pinned refusal conditions are byte-identical; the guard is executed under `bash` with a `docker` shim in the test, not pattern-matched.
  - **HOST-022** (hosted installs start on a bundled PostgreSQL — #3159): SQLite reached end-of-support on 2026-09-01 (#1278), and every one-click channel (DigitalOcean 1-Click, the AWS AMI, Vultr, compose-only templates) runs `docker-compose.hosted.yml`, so the database default lives there. The hosted file carries a `postgres` service (`postgres:16-alpine`, named volume `postgres-data`, `*default-logging`, `no-new-privileges`, `pg_isready` healthcheck, no published port) on `trinity-platform-network` **only** (agents cannot route to it, #589); backend and scheduler `depends_on` it `service_healthy`. `POSTGRES_PASSWORD` is required (`:?`), so a compose-only consumer cannot render the file without one. Backend and scheduler read `DATABASE_URL=${DATABASE_URL-postgresql://trinity:${POSTGRES_PASSWORD}@postgres:5432/trinity}`: **unset** resolves to the bundled server; a set-but-empty value selects SQLite, which is refused at boot (HOST-023). `start.sh --hosted` (`ensure_hosted_database`, run after the HOST-015 data-switch guard and before `compose pull`) generates `POSTGRES_PASSWORD` (`openssl rand -hex 24`) when `.env` has none, and refuses when the `postgres-data` volume already exists without one; then `ensure_database` refuses an install that still holds a SQLite `trinity.db` (not yet copied) and points it to `docs/migrations/SQLITE_TO_POSTGRES.md`; it never rewrites an existing `DATABASE_URL`. An existing SQLite install therefore never boots an empty PostgreSQL beside its `trinity.db`. A manual update that skips `start.sh` fails to render (no `POSTGRES_PASSWORD`) before it can flip the database. `.env.example` keeps `DATABASE_URL` commented, because `start.sh` copies it to `.env` on a new install. The service, its volume, the two `depends_on` edges and the two `DATABASE_URL` lines are the allowlisted hosted-only divergence in the HOST-005 parity test; `docker-compose.prod.yml` keeps the operator-managed database. The Packer provision step pre-pulls `postgres:16-alpine` (the AWS AMI reuses it). Nightly backups (#2216) use the backend image's `pg_dump` (`postgresql-client-17`, which dumps a 16 server); a test pins the client major at or above the hosted server's.
  - **HOST-023** (every compose file runs PostgreSQL, SQLite is refused at boot — #4175): `docker-compose.yml`, `docker-compose.prod.yml` and `docker-compose.hosted.yml` all run the `postgres` service by default and require `POSTGRES_PASSWORD`. The backend and scheduler images set `TRINITY_REQUIRE_POSTGRES=1`, and inside an image: (a) `db/engine.py::refuse_sqlite_backend` refuses a SQLite selection before anything touches the file; (b) `alembic_runner.upgrade_to_head` refuses when the SQLite file has data and PostgreSQL has no users, including when empty tables remain from a failed copy. Compose's default URL makes "no `DATABASE_URL`" invisible to the backend, so (b) is the check that protects data. `start.sh` applies the same decision before `compose pull`. `python -m db.sqlite_to_postgres` moves an install from the refused state: snapshot, SQLite runner on the snapshot, Alembic schema, one-transaction copy, rowcount verification. `TRINITY_POSTGRES_VOLUME` reuses an existing data volume, so an install on a separate container adopts the service with no data copy. Tests: `tests/unit/test_4175_sqlite_refusal.py`, `tests/unit/test_4175_sqlite_to_postgres.py`.
  - **HOST-024** (the frontend reads the request headers a sign-in proxy sends): an authenticating reverse proxy in front of Trinity (oauth2-proxy and the like) keeps its session in cookies split into chunks of up to 4 KB and sets one CSRF cookie per sign-in it starts, so with the cookies other applications set on a parent domain the Cookie header passes nginx's default `large_client_header_buffers 4 8k` and nginx answers "400 Request Header Or Cookie Too Large" before any route runs. The bundled frontend reads request headers with 4 x 32k buffers by default; `TRINITY_CLIENT_HEADER_BUFFER_SIZE` (prod and hosted compose, frontend service) selects 8k, 16k, 32k or 64k, and any other value stops the container. `render-nginx.sh` writes one of four fixed lines to `/etc/nginx/generated/client-header-buffers.conf` (the variable's value is never copied into the configuration), and the shared server body includes it at server level, so both listeners use it and an http-level override an operator mounted into `conf.d` does not make nginx refuse to start with a duplicate directive. Tests: `tests/unit/test_frontend_client_header_buffers.py`.
- **Outstanding (AC4)**: the cloud-init user-data example (`trinity-ops-public/provision/cloud-init.sh`) taking admin password / domain / optional Cloudflare Tunnel token. Cross-repo, so it does not land here; #2280 stays open until it does.
- **Explicit non-goals (flagged, not filed)**: arm64/multi-arch publishing (amd64 covers DigitalOcean Droplets and Vultr Cloud Compute; cross-building the ~1.9 GB agent base under QEMU is slow and flaky — gate it on Hetzner CAX / Umbrel actually needing it), image signing/attestation, and making the agent base image reference configurable (rejected: it would require widening the SEC-172 allowlist, and retagging achieves the same result with no security surface).
- **Tests**: `tests/unit/test_2280_hosted_compose_parity.py`, `tests/unit/test_3159_hosted_postgres.py`, `tests/unit/test_2280_publish_workflow_and_stop.py`, `tests/unit/test_2390_start_sh_env_and_project_name.py`, `tests/unit/test_2528_compose_file_sets.py` (+ CI `container-security.yml` → `verify-compose-file-sets`)
- **Docs**: `docs/DEPLOYMENT.md` (server install + TLS + the supported compose file sets), `docs/AGENT_INSTALL_GUIDE.md` (Step 1)
- **Flow**: `docs/memory/feature-flows/hosted-install.md`

### 8.10 Install Provenance & First-Run Hardening Guide (#2380)
- **Status**: ✅ Implemented (2026-08-28) — OSS core, no entitlement gate
- **GitHub Issue**: #2380 (epic #2332 — one-click hosted install); sits on #2280 (§8.9), beside #2281 (DigitalOcean Marketplace listing, which writes the marker)
- **Description**: Record **how** an instance was installed, and show a first-run hardening guide (a real domain, then a Cloudflare Tunnel) on installs known to have landed on a public cloud VM at a bare IP — the marketplace images and the DigitalOcean install script (`do-script`) — and **nowhere else**. HOST-010 names a provisioned droplet as the one deliberate exception to Trinity's TLS posture: it comes up on a bare public IPv4 with no domain, no network configuration, and an operator who has not chosen a TLS posture. Every other install — the entire managed fleet included — is either already correct or configured by someone who chose its posture.
- **Requirements**:
  - **PROV-001** (provenance is the gate, not observed TLS/network state): measured across the managed fleet, every instance serves plain HTTP with no `DOMAIN` and no `HTTPS_ENABLED`, reachable on a `100.x` Tailscale CGNAT address — **structurally identical to an unhardened public droplet**, and already correct, since HTTP over a WireGuard tunnel is encrypted transport. A "no TLS configured → warn" rule therefore fires permanently on every instance the platform has, paying clients included. No environmental signal separates the two cases; the install channel does.
  - **PROV-002** (the marker is an env var, recorded once): `TRINITY_INSTALL_SOURCE` — written into `.env` by whatever provisioned the box (a Marketplace Packer script, cloud-init, an install script) — is read at boot by `database._record_install_source` and persisted to `system_settings.install_source`. Every later read comes from that row, never the env. An env var rather than a marker file (`/etc/trinity/install-source`, which the issue also offered) because `config.py` reads zero files today and a file needs a read-only bind mount added to all three compose files — the packaging class this codebase has shipped repeatedly (#1039, #1056, #1707), where the value never reaches the container and the feature is silently inert forever. Forwarded in `docker-compose.yml`, `.prod.yml` and `.hosted.yml`; the hosted file is the one a droplet actually runs. The §8.9 parity test compares **prod ↔ hosted only** — it never reads `docker-compose.yml` — so it catches dropping the variable from hosted alone, which is the case that matters, and would not catch dropping it from both or from the dev file.
  - **PROV-003** (write-once, and that is a security property): `_record_install_source` never overwrites an existing row — a differing marker is logged, not applied. Provenance is a fact about an installation *event*; if a later `.env` edit could rewrite it, it would answer "what does this box currently claim" rather than "how was this box installed", and the marketplace gate would be self-assertable by anyone who can edit a file. The same property is enforced at the read side: `settings_service.get_install_source` has **no env fallback**, so an unrecorded install cannot be talked into a marketplace verdict by setting the variable after the fact.
  - **PROV-004** (an unrecognised marker records NOTHING — not even `unknown`): recording `unknown` would combine with PROV-003 to freeze a typo permanently. Leaving the row absent reads as `unknown` all the same, while letting a corrected marker land on the next boot. Absent, empty, unrecognised, and unreadable all resolve to `unknown`, never toward a marketplace value. The marker is **normalised** (`.strip().lower()`) before matching, so `  DO-Marketplace  ` is accepted — `.env` is a script-written trusted channel, and normalisation can only map onto a value already in the closed set, widening what is *spelled* acceptably without widening what is *accepted*.
  - **PROV-005** (the API cannot write or clear it): `install_source` is 422-blocked on **both** the generic `PUT /api/settings/{key}` and `DELETE /api/settings/{key}`, and there is deliberately no dedicated write route to point at. The DELETE block is not symmetry: because the recorder is write-once, a delete is precisely the move that *unlocks* a rewrite (delete the row, edit `.env`, restart), so blocking the write while leaving the delete open would be no gate at all — the ent#14 template-registry guard's reasoning, sharpened. Without these an admin (or, on a default admin-owned install, anything holding an admin's credential) could summon the guide on a managed instance or suppress it on a droplet that needs it.
  - **PROV-006** (surfaced on the existing flag channel, never a new endpoint): `GET /api/settings/feature-flags` carries `install_source` (string — `platform_default_model` is the precedent for a non-boolean there), `marketplace_install`, `hardening_guide_eligible` and `install_tls_posture`. The two booleans are **separate gates, not one renamed**: `marketplace_install` answers "did this come from a vendor listing" (`config.MARKETPLACE_INSTALL_SOURCES`); `hardening_guide_eligible` is the guide's gate (`config.HARDENING_GUIDE_INSTALL_SOURCES` = that set ∪ `do-script`, via `settings_service.is_hardening_guide_eligible`). Widening `marketplace_install` instead would make a doc-driven install claim a marketplace provenance it does not have. Neither includes `script` or `unknown`, and both are resolved server-side so the browser holds no second copy of which provenances qualify (the ent#386 rule). `GET /api/version` carries `install_source` too, for operator support — threaded into `_build_version_payload` as a **parameter**, because that function is exec-sliced by its own tests and must stay stdlib-only (the #1443 `edition` constraint).
  - **PROV-007** (honest state — the guide reports what it can actually know): `install_tls_posture` is `unconfigured` / `http` / `https-ip` / `https-domain`, derived by the pure `settings_service.classify_advertised_url` from the URL the instance is configured to hand out (`public_chat_url`, else the baked `FRONTEND_URL`). **Nothing probes a socket or reads a certificate** — TLS terminates outside the backend (HOST-010), so no in-process check can observe the real posture. The field is named for, and the UI copy must claim, what the instance *advertises*; it never asserts "secure". Derived rather than returning the URL because that read is admin-only while this surface is not.
  - **PROV-008** (an IP certificate is a posture to upgrade, not a fault): Let's Encrypt IP-address certificates went GA 2026-01-15 (ACME `shortlived` profile, ~6-day validity, `http-01`/`tls-alpn-01` only — no DNS-01), and DigitalOcean's own 1-Click authoring rules direct vendors to ship Caddy with them. So a marketplace droplet can come up on genuinely browser-trusted HTTPS at a bare IP with zero user input. The guide is an **upgrade prompt** — a ~6-day renewal cycle at an unmemorable address on the open internet — not a warning that something is broken, and its copy must not read as one.
  - **PROV-009** (two steps that stack, not alternatives): a real domain (point an A record at the droplet and save it as the Public URL; on a `--provision` host Caddy then obtains an ordinary certificate for it on first request, PROV-015) **then** a Cloudflare Tunnel, so the server stops listening on the public internet. A tunnel, not a VPN (decided 2026-09-01, #2564): a VPN reaches the same posture but breaks every inbound integration — Telegram, WhatsApp, VoIP, public agent links and webhook triggers all call in. VPN stays a documented deployment mode in `docs/DEPLOYMENT.md`; it is off the guide only. The tunnel needs the name, so the guide presents them in succession, never either/or, and the tunnel stage carries no button: `TUNNEL_TOKEN` lives in `.env` and the service starts under a compose profile, neither of which a container can reach.
  - **PROV-010** (two stages in one skippable step, completed by server state): since ent#581 the guide is the `secure` step of the first-run overlay (`components/onboarding/steps/StepSecure.vue`, dispatched by `FirstRunOverlay.vue` over the `firstRunSteps.js` registry; it replaced `HardeningGuide.vue`). It applies only when the flags have loaded AND the viewer is a verified admin AND `hardening_guide_eligible` AND the posture is not `https-domain`; a skipped step does not re-open the overlay. Posture also selects the **stage** the step speaks to: `hardeningStage()` maps `https-domain` → `tunnel` and anything else → `address`, so the one step carries the domain field, then the tunnel guidance — and once the posture is `https-domain` the step reads done and, opened again (a re-open lists every eligible step), speaks only to the optional tunnel. Skipping is localStorage (the ent#319 `firstRun.js` precedent — no new endpoint, no server row; a pre-ent#581 address-stage dismissal, `trinity_hardening_guide_dismissed`, counts as a skip); completion is server state, so a configured domain completes the step with no client state at all. Admin is a real gate: the step's one action saves the Public URL, an admin-only setting that also lives in Settings → General. On a `--provision` host that field is the whole step, because Caddy obtains the certificate itself behind the backend's `ask` gate (PROV-015). **Server state, not verified fact** — the posture reads an operator-declared address, so any https domain in `public_chat_url` completes the step whether or not DNS resolves or a certificate exists. Deliberate (it is the AC's completion condition, and an admin can already skip outright), and deliberately held to a lower bar than PROV-003: that one decides whether the surface may exist, this one only decides whether a nudge is still useful. The copy still claims configuration, never a handshake: Trinity issues no certificate itself; the web server in front "is configured to obtain one for the name you save".
  - **PROV-010 amended (ent#581)**: the card is now the `secure` step of the first-run overlay (`components/onboarding/steps/StepSecure.vue`). Visibility moved to the registry (`firstRunSteps.js`: admin ∧ `hardening_guide_eligible` ∧ posture ≠ `https-domain`); dismissal is the overlay's per-step Skip (an existing `trinity_hardening_guide_dismissed` reads as that skip); the Public URL field sits in the step rather than behind a link to Settings; `https-domain` reads the step as done and its copy speaks only to the optional tunnel. `POSTURE_COPY` is unchanged.
  - **PROV-011** (the marker's producer is `start.sh --provision`): `provision_site` writes `TRINITY_INSTALL_SOURCE` to `.env` — the `--provenance` argument if given, else the cloud's default (`do-script` for `--cloud digitalocean`, `aws-script` for `--cloud aws`, PROV-019; `--cloud vultr` takes the generic `script`, since a hand-run Vultr install is not a supported lane and the marketplace one passes `--provenance vultr-marketplace` explicitly). The Packer first boot passes `--provenance do-marketplace`; the doc installer (PROV-014) takes the default. The script does not validate the value; PROV-004 drops an unrecognised one at boot. An install that does not pass through `--provision` (a plain or `--hosted` `start.sh`) still writes nothing, reads `unknown`, and never sees the guide — PROV-004's contract working, not a gap.
  - **PROV-012** (one provisioning implementation, four callers): `scripts/deploy/start.sh --provision --cloud <digitalocean|vultr|aws>` brings a bare Ubuntu VM to the state the install already assumes, in two phases. **Machine** (`--machine-only`, IP-independent, safe to bake): Docker, Caddy pinned to 2.11.4 with a 2.11.3 floor asserted after install (the first release that can issue Let's Encrypt IP certificates, caddyserver/caddy#7399; no `apt-mark hold`, which would block security updates), ufw (22/80/443), and `trinity-docker-firewall.service` (PROV-013). **Site** (`--site-only`, once per instance): the instance's own IP from the metadata service, the `.env` keys only the machine knows (`FRONTEND_PORT=8081` so Caddy owns 80/443, `FRONTEND_URL=https://<ip>`, `TRINITY_INSTALL_SOURCE`, `TRINITY_IMAGE_TAG` when set), the Caddyfile (PROV-015), and a certificate poll recorded in `/etc/trinity/tls-status` — never fatal, since an instance on HTTP with an honest warning beats one that refuses to boot. With neither flag, both run in order. Callers: the Packer bakery (`01-provision.sh` → `--machine-only`, which exits without installing Trinity), the 1-Click first boot (`firstboot.sh` → `--site-only --provenance do-marketplace --hosted --unattended`), the doc installer's user-data (PROV-014), and Vultr's vendor data (PROV-017). Every `apt-get` in the machine phase goes through `provision_apt`, which carries `-o DPkg::Lock::Timeout=600`: on an imageless first boot Ubuntu's own apt-daily / unattended-upgrades hold the dpkg lock, and a non-interactive `apt-get` that does not wait exits 100 under `set -e` — the Packer bakery's `cloud-init status --wait` remedy is unavailable to a script cloud-init is itself running. The `packer/` copies — their own Caddyfile, `.env` writer, `docker-firewall.sh` and unit — are deleted: three copies had already drifted (8081 missing from the image's DROP list, #2281 review C1). Off by default, and refuses unless root + Linux + a reachable metadata service, because it resets ufw and claims :80/:443. `.env` keys go through the shared `scripts/deploy/env-file.sh::set_env_key`, which rewrites the line rather than `sed`-substituting a user-controlled value (`&`, `\` and the delimiter mangle it silently). `start.sh` also writes an `ADMIN_PASSWORD` from the environment through to `.env` when `.env` has none, never overwriting one.
  - **PROV-013** (the container firewall has no port list, and containers cannot reach the metadata service): Docker's published ports are evaluated ahead of ufw's chain, so `ufw deny` is inert against them. `scripts/deploy/docker-firewall.sh` owns a `TRINITY-FW` chain jumped from `DOCKER-USER`, in load-bearing order: RETURN `RELATED,ESTABLISHED` (replies to container-opened connections — without it agents lose outbound internet); DROP `-d 169.254.0.0/16`; DROP `-i docker0` / `-i br+` with `--ctstate DNAT` (a container reaching a published port through the host, which Docker DNATs when the port belongs to a container on another bridge — trinity-enterprise#1362); RETURN `-i docker0` and `-i br+` (container→internet, container→container); DROP everything else. **Inverted, not enumerated**: the replaced `DROP_PORTS` list is this repo's most-shipped bug shape (#1039, #1056, #1707, #1871) and had shipped here, so now every published port is closed from off-box whatever its number, including one added to compose tomorrow. Users reach Caddy on 80/443 — host ports, which never traverse this chain. Naming what is inside rather than the outside interface also covers a private VPC interface. The link-local DROP sits **ahead of** the bridge RETURNs, or container traffic returns before reaching it: the metadata service serves user-data verbatim for the life of the machine, and a 1-Click droplet given a password at create time holds it in user-data (#3942) — an agent is precisely the untrusted-code case. A range, not the single address: the property blocked is "link-local", not one host. Idempotent and atomic (the chain is rebuilt on every run by one `iptables-restore --noflush` transaction, so a refused rule leaves the previous chain intact and a rule added to the script reaches an existing install on its next boot; the jump is inserted only after the chain is populated), reapplied every boot by the unit, and IPv4 only — Docker maintains an IPv6 `DOCKER-USER` only with daemon IPv6 enabled, which no Trinity compose file sets. The unit replaces `iptables-persistent`, which ufw `Breaks:` (apt would silently remove ufw).
  - **PROV-014** (a prompting installer on the operator's machine, recording `do-script`): `scripts/deploy/trinity-do-create.sh`, run locally from a release tag. It checks `doctl` is installed and signed in **before** asking anything, then prompts for region and name and confirms the monthly cost. It asks for **no** admin password (#3799): the user-data exports `ADMIN_PASSWORD_SOURCE=browser`, so the droplet boots with no admin and the operator creates it at `/setup` when the installer prints the address (the ent#580 claim, with its accepted window). A password in user-data cannot be removed from the droplet: cloud-init rewrites `user-data.txt` on every boot, pickles the datasource into `obj.pkl`, and the metadata service serves it for the droplet's life. It asks for **no** Claude credential: the first sign-in opens the onboarding overlay, whose blocking Connect Claude step takes a subscription token or an API key, checks it with Anthropic and hands it to the agents that have none (trinity-enterprise#582), so a token typed into the installer would only be an unchecked duplicate. It creates a stock `ubuntu-24-04-x64` droplet (`s-4vcpu-8gb`, HOST-011's 8 GB) with every SSH key already on the account attached, whose user-data clones the pinned tag to `/opt/trinity`, runs `start.sh --provision --cloud digitalocean --hosted --unattended`; locally it polls `https://<ip>/` with normal certificate verification for up to 15 minutes. Prompts rather than a file to edit; the user-data temp file is removed on exit. Portability (#2683): a full `mktemp` template (GNU rejects a bare `-t NAME`); a snap `doctl`'s private `/tmp` (the file goes under `$HOME`, and an unset `$HOME` is refused before the first prompt); every value interpolated into the user-data (the tag) `'\''`-quoted, since a `'` otherwise breaks first boot after the droplet is already billing; and an empty SSH-key array under `set -u` on macOS's bash 3.2. The default tag is pinned to `VERSION` by a test. `do-script` is its own provenance, distinct from `script`, because `--cloud digitalocean` refuses to run unless DigitalOcean's metadata service answers — a fact the machine established, not a claim typed in. It is guide-eligible (PROV-006) and **not** a marketplace install.
  - **PROV-015** (a domain is a Settings field that gets a certificate — on-demand TLS behind an `ask` gate): the provisioned Caddyfile serves `https://<ip>` on the `shortlived` profile (the only browser-trusted certificate without a domain; it carries DigitalOcean's `X-DO-MARKETPLACE` header only for `do-marketplace` provenance, since the doc install did not come from the catalog) and a catch-all `https://` site with `tls { on_demand }`, gated globally by `on_demand_tls { ask http://127.0.0.1:8000/api/public/tls-allowed }`; `http://` redirects to HTTPS. `GET /api/public/tls-allowed?domain=` (`routers/public.py`) answers 200 only when `domain` — lowercased, trailing dot stripped — equals the hostname **parsed** (`urlparse`, never a substring match) from `settings_service.get_public_chat_url()` (the saved row, else `PUBLIC_CHAT_URL`), so `evil-example.com` cannot ride on `example.com`. Unauthenticated by necessity (Caddy holds no credential and calls it mid-handshake); it discloses only whether a guessed hostname matches, which DNS answers anyway. It **fails closed** — 404 on no domain, no configured URL, a failed settings read, or a mismatch — because `on_demand` without a working gate makes the instance request certificates for any name pointed at it, until the ACME account is rate-limited and the operator's own renewals fail. The shape exists because Trinity is containerised and cannot rewrite the Caddyfile or reload Caddy: Caddy asking Trinity moves no privilege, and the operator never needs a root shell. Only a `--provision` host has this Caddyfile; elsewhere the route exists and nothing calls it.
  - **PROV-016** (the tick is earned, and the name is canonicalised — #2691): `public_chat_url` is a string an operator typed, so the posture can only ever say *saved*. Claiming the domain WORKS needs evidence, and the only evidence available in-process is the `ask` gate itself: reaching it means Caddy is mid-handshake for exactly the saved name and a certificate follows. An authorised gate call therefore latches `public_url_reached_at` as `<iso>|<host>` (`routers/public.py::_latch_public_url_reached`, off the event loop via `to_thread`, memoised per process, never raises — it runs inside a TLS handshake), `is_public_url_reached()` compares that host to the one in force, and `GET /api/settings/feature-flags` carries the result as the boolean `public_url_reached`. **The host is stored rather than the row cleared on save**: a stale row (restored backup, direct edit, a writer that is not the PUT) then describes a name that no longer matches and reads as not-reached, and there is no interleaving where a handshake landing mid-save is wiped by the save that provoked it. **Only Caddy's own `ask` latches** (`_is_caddy_ask`): the same route is reachable from the public internet, because Caddy proxies to the frontend and nginx forwards `/api/` to the backend, and the domain is published in every webhook URL — so without that guard `curl https://<ip>/api/public/tls-allowed?domain=…` would flip the instance to *reached* with no DNS record in existence. It is distinguished by the forwarding headers nginx always sets and the loopback authority Caddy dials, which makes the stamp unforgeable from the public front door — not from inside the Docker network, where an agent container can send the same shape to `backend:8000`. That residual is accepted because the stamp is advisory (no certificate, access or data follows from it), and a source-address check cannot close it: Caddy reaches the published port from a bridge gateway, not loopback. An unrecognised caller costs the stamp, never the certificate. The `secure` step shows *Domain saved* until it flips and *Domain reached* after, and Settings → General reports the same two states. **Completion is unchanged** (PROV-010 still completes on posture), so no established install re-opens the overlay — the tick is a claim about the connection, the step is a claim about the operator's part. A DNS lookup at save time was rejected as the mechanism: a Cloudflare-proxied record, a load balancer or a reserved IP all resolve somewhere other than this instance BY DESIGN, so the check would fire hardest on the posture PROV-009 recommends next. Two defects fixed alongside: the gate compared hostnames **without IDNA**, so an internationalised domain could never obtain a certificate (SNI is ASCII, Caddy asks about the A-label; both sides now go through `utils/url_validation.py::canonical_host`), and the generic settings PUT accepted any string for this key — `htp://typo.com` stored cleanly and the Telegram/WhatsApp back-fill immediately re-pointed live bindings at it, so a value classifying as `unconfigured` is now refused **before** the write with a named error (plain `http://` stays legal — the managed fleet advertises exactly that behind a tunnel).
  - **PROV-017** (Vultr is imageless — the script IS the artifact, #2282): the Vultr Marketplace listing carries no snapshot. Vultr runs `scripts/deploy/vultr-vendor-data.sh` once, as root, through cloud-init on a clean **Ubuntu 24.04** (Ubuntu because `provision_machine` installs Docker from Docker's Ubuntu apt repository), and it does what a snapshot would otherwise have baked: resolve the release, clone it, call `start.sh --provision --cloud vultr --provenance vultr-marketplace --hosted --unattended`. First boot therefore costs ~4 minutes (apt + a ~1.6 GB image pull; measured end to end on a `vc2-4c-8gb` in Frankfurt) against the DigitalOcean image's ~2 — the deliberate trade for having nothing to rebuild, re-review and re-publish per release. **The release is resolved, not carried** (`releases/latest`, which excludes the RCs `/release` cuts with `--prerelease`), because the copy that actually runs lives in Vultr's portal: a literal in this repo would be a pin nothing can enforce, and a `VERSION` test would guard the wrong copy while forcing an RC tag into it mid-cycle. A failed resolve ABORTS — a successful install of the wrong release is invisible to the customer and to us. `TRINITY_IMAGE_TAG` is **exported**, or `start.sh` persists nothing and `resolve_image_tag` silently falls back to the `latest` docker tag. **No admin is provisioned** (ent#580): `ADMIN_PASSWORD_SOURCE=browser`, so the first visitor claims the instance at `/setup` and no password ever enters Vultr's metadata service, which serves app variables to every host process for the life of the machine (ent#622 item 2). The IP comes from Vultr's plain-text value endpoint `http://169.254.169.254/v1/interfaces/0/ipv4/address` — no header, no JSON: that read is also the "am I on a cloud VM" guard and runs BEFORE any package is installed, and stock Ubuntu has curl but not jq. **Honest status without a snapshot**: the script installs its own `/etc/update-motd.d/99-trinity` before anything can fail and writes `/etc/trinity/firstboot-failed` from an EXIT trap (`set -e` exits silently), so a boot that dies still says why and prints a retry command; the clone is guarded by `[ -d /opt/trinity/.git ]` so that retry resumes. `umask 022`, never 077 — the backend runs as UID 1000 and bind-mounts `./config` read-only, and a root-only clone empties the template catalog with no error at install time. The 8 GB floor (HOST-011) is enforced by the listing's Minimum CPU (4 vCPU) and RAM (8 GB) settings, which keep smaller plans off the deploy page. The script still warns and installs anyway below 8 GB, because the same file runs as plain User Data where nothing enforces a minimum, and a running instance with an honest banner beats one that refuses a plan already paid for. Listing copy, the vendor-portal App Instructions and the per-release runbook: `scripts/deploy/vultr-marketplace.md`.
  - **PROV-017** (a VPN-only instance has a URL to browse — #2692): every site in the provisioned Caddyfile is matched by HOSTNAME, and it has two — the instance's public IP and the saved domain — so a private address matches neither, the `ask` gate refuses it (PROV-015, correctly: that refusal is the anti-abuse rule), and carrier-grade NAT space cannot be validated by any public CA regardless. An operator who moved onto a VPN and closed 80/443 therefore had shell access and nothing to open in a browser. `PRIVATE_NETWORK_CIDRS` (space-separated CIDRs in `.env`, empty by default) renders an `@private remote_ip` matcher into the `http://` site that reverse-proxies those sources instead of redirecting them to HTTPS — plain HTTP costs nothing there, because the VPN already encrypts the transport, which is the same posture the managed fleet runs. **Source address, never the `Host` header:** a header is caller-supplied, so a `host_regexp` match would let anyone on the internet send `Host: 100.64.0.1` to port 80 and be served the login page in cleartext having bypassed the redirect; a source address cannot be forged into a completed TCP handshake. `0.0.0.0/0` and `::/0` are refused, non-CIDR tokens are dropped with a warning rather than rendered, and the generated file is `caddy validate`d before the reload — an invalid config stops the web server outright, which on a box reached only over the network is indistinguishable from bricking it. Applying a change is `--caddy-only`, a phase that re-renders the config alone: the site phase also rewrites `FRONTEND_URL` and `TRINITY_INSTALL_SOURCE`, so re-running it for one variable would silently re-stamp a marketplace droplet's provenance as `do-script`. Default empty = today's behaviour exactly, every HTTP request redirected.
  - **PROV-018** (an instance-ID claim gates the first admin on AWS — #3004): AWS Marketplace review requires that creating the first user proves the buyer controls the instance with a value unique to it, asks for no PII, and presets no password. `ADMIN_PASSWORD_SOURCE=instance-id` is that mode, next to `browser` (ent#580): `ADMIN_PASSWORD` stays blank, and provisioning writes the EC2 instance ID (read from IMDSv2 on the host) to `${TRINITY_DATA_PATH}/setup-claim`, one line, mode 0600, owner 1000:1000, visible to the backend as `/data/setup-claim`. The backend never queries IMDS. `GET /api/setup/status` returns `claim_required: "instance-id"` (else `null`), with no value or hint. `POST /api/setup/admin-password` takes `claim_code`; after the existing-admin refusal and the `unset` backstop, it checks the per-IP login rate limit, compares trimmed, lowercased bytes with `hmac.compare_digest`, records a failure and returns one generic 403 on a mismatch, a missing code, or a missing/empty/unreadable claim file (fail closed). Password work runs only after the claim passes. On this path email is optional (overrides ent#49 for this mode only): a given email is shape-checked and bound as the sign-in identity; a blank one leaves the admin signing in as `ADMIN_USERNAME` + password, and the operator intake never runs without an email. After password and email validation the claim file is taken by atomic rename (one winner among concurrent correct claims; the loser gets the same 403), restored if the password write raises, and deleted after setup succeeds; a failed delete is logged and never fails setup. `start.sh` keeps the password blank under `instance-id` exactly as under `browser`, and `verify-platform.sh` accepts the blank. The mode is keyed on `ADMIN_PASSWORD_SOURCE`, never on `install_source`, so `aws-script` installs get the same gate as `aws-marketplace`.
  - **PROV-019** (AWS is a second `--cloud`, and an EC2 address is not permanent — #3004): `start.sh --provision --cloud aws` runs the same two phases as PROV-012 on Ubuntu 24.04 EC2. The instance's address comes from IMDSv2 (a `PUT /latest/api/token` session token, then `meta-data/public-ipv4`); an instance launched with IMDSv2 required refuses a token-less read. The "is this a cloud VM" guard is the token itself on AWS, so an instance in a subnet with no public IPv4 is told exactly that ("auto-assign a public IP or attach an Elastic IP") instead of "not an aws instance". Provenance defaults to `aws-script`; the AMI's first boot passes `aws-marketplace`. `aws-marketplace` is a marketplace install; both are hardening-guide eligible, on PROV-014's reasoning (the installer proved it is on EC2). `X-DO-MARKETPLACE` stays keyed on `do-marketplace`. **Admin claim**: on `--cloud aws` a site phase that has no `ADMIN_PASSWORD` (environment or `.env`) and no `ADMIN_PASSWORD_SOURCE` exports `ADMIN_PASSWORD_SOURCE=instance-id`, so the doc-driven install and the AMI get the same instance-ID claim (PROV-018). When that source is exported, the site phase writes the claim file `<data path>/setup-claim` (the backend's `/data/setup-claim`): the IMDSv2 instance ID, one line, mode 0600, owner 1000:1000, written to a temp file and moved into place, only when absent and only when `.env` does not already record `ADMIN_PASSWORD_SOURCE=instance-id` — so a re-run never puts back a claim the backend removed after the admin was created. The instance-ID source on any other cloud stops the install. **Address changes**: EC2 releases the public IPv4 on stop, and an Elastic IP can attach after first boot has already read the temporary address. Every site phase (all clouds) writes `trinity-ip-refresh.service` + `.timer` (1 min after boot, then every 5 min) running `start.sh --provision --cloud <cloud> --refresh-ip` (plus `--hosted` when the install used it), logged at `notice` with `LogLevelMax=notice` so the service manager's per-run lines stay out of the journal. The phase prints no banner and exits silently when the metadata address is empty or equals `/etc/trinity/public-ip`. Otherwise it rewrites the Caddyfile (provenance read back from `.env`, never re-stamped) and the certificate poll, rewrites `FRONTEND_URL` only while it still equals `https://<old ip>` (an operator's domain is kept; the Caddyfile holds no operator content — the domain is served by its on-demand site, and `PRIVATE_NETWORK_CIDRS` is re-read from `.env`), recreates the backend alone (`up -d --no-deps --no-build --pull never backend`, the only service reading `FRONTEND_URL`), and writes `public-ip` **last**, so a failed step is retried on the next tick. It never runs the install: a stop/start must not pull or upgrade Trinity. The check runs under `||`; every write runs outside it, so `set -e` applies. **No public IPv4 at first boot**: the site phase records everything that needs no address first (`.env` keys, provenance, the admin path with `ADMIN_PASSWORD_SOURCE=instance-id` written beside the claim file), then, finding no address, installs the refresh units, writes `/etc/trinity/site-pending` and stops. The next tick that sees an address runs the site phase and the install as the recorded provenance (the one refresh that continues into the install), so an Elastic IP attached later finishes the setup with no shell. `provision_caddyfile` leaves a running Caddy alone when the rendered file is byte-identical, so a refresh that keeps failing at the backend step does not drop connections every five minutes. Every `--provision` run holds `/run/trinity-provision.lock`: the refresh takes it non-blocking and skips the tick when busy, other phases say they are waiting before blocking. The AMI build refuses, right after the clone, a tag whose `start.sh` has no AWS support. The AMI (`packer/aws/`) is built in us-east-1 from Canonical's Ubuntu 24.04 (owner `099720109477`), IMDSv2-only, ENA, unencrypted 25 GB gp3, public (`ami_groups = ["all"]`) for the CloudFormation lane, from a pinned tag, and reuses `packer/digitalocean/files` and `01-provision.sh` with `TRINITY_CLOUD=aws` (baked into `/etc/trinity/cloud`, which first boot reads). The AWS cleanup step runs `cloud-init clean --logs --machine-id`, which deletes `/var/lib/cloud/scripts/`, so it restores the first-boot hook afterwards and fails the build unless the hook is present, no `authorized_keys`/host keys/history remain, SSH password login is off, root is locked, and no `setup-claim` or `.env` is baked. `packer/aws/trinity.cfn.yaml` creates the instance (a network interface with a public IPv4 in an optional `SubnetId`/`VpcId`, else the default VPC), a security group (80/443; 22 only from an operator-given CIDR), an Elastic IP and no IAM role, and outputs the URL and the instance ID. Containers reach no metadata service (PROV-013). **No-SNI clients** (curl and browsers, for an IP URL) get the IP certificate: Caddy picks the automation policy from the raw ServerName before `default_sni` applies, and an empty name matches any subject-less policy, so a bare `https://` on-demand site captured them and its `ask` refused the IP (on EC2, where the public IP is NATed, every visit). The Caddyfile therefore sets global `default_sni <ip>` and gives the on-demand domain site hostname-wildcard addresses (`https://*.*` … six labels), which an empty name cannot match; each change alone still fails. Applies on every cloud; on an IP bound to the interface (DigitalOcean) no-SNI and domain requests behave as before. Domains deeper than six labels get no on-demand certificate.
  - **PROV-020** (an emailed setup link, the admin email bound by the claim — trinity-enterprise#1312): an `instance-id` install (PROV-018) can be claimed from a link a provisioner emails to the person who will own it. The person opens the link, chooses a password, and is signed in; no agent and no human is on the path. The claim file `/data/setup-claim` has a second form, `email-bound:<secret>` (64 lowercase hex), built before anyone signs up: the link's code is the HMAC of the owner's email under that secret, so the provisioner never holds the email and the code works for that one address only. A request in this form must carry an email and the matching code; a blank email, another email, a code for another secret or a malformed secret line all get PROV-018's one generic 403 and failed-attempt record, before any password work. That email becomes the admin's sign-in identity. The instance-ID form is unchanged in every byte, a stored value is never length-checked, and `GET /api/setup/status` does not reveal which form the file holds. The take re-reads and re-verifies the taken file, so a claim replaced between the check and the take is refused, and every restore creates the claim path exclusively so it never overwrites a newer claim. Nothing logs the code, the secret or the email. The page (`SetupPassword.vue`) reads `claim` and `email` from the fragment or the query, only on an `instance-id` install, clears them from the address bar at once (on every install), hides the instance-ID field, shows the link's email read-only, and answers a refused, incomplete or reloaded link with one card naming the next step; a reload keeps only a non-secret `sessionStorage` flag. A link opened after setup lands on `/login?notice=setup-complete`. A query link must not leak either: nginx serves `/setup` and `/setup/` with no access log and `Referrer-Policy: no-referrer` (`architecture/security.md`), and `utils/scrub.js` redacts `claim=`. Those protections stop at the bundled nginx: a query-form link still reaches any proxy in front of it, which is why the sent link carries the code in the fragment. **Registration terms at setup (trinity-enterprise#1329):** an optional module may register a provider of registration terms (`services/setup_registration.py`: `register_provider(p)`, where `p` implements `async current_terms() -> {"version", "title", "text", "url"}` and raises when it cannot answer; it is called with nothing from the caller). With none registered nothing changes: `GET /api/setup/registration-terms` is 404 and setup is byte-for-byte as above, so a self-installed instance sees no terms. With one registered, `GET /api/setup/registration-terms` (unauthenticated, no parameters — it never reads or forwards the claim code) answers the provider's terms while `setup_completed=false` (404 after), cached 60 s, or 503 `{"code": "registration_terms_unavailable", "retryable": true}`; a malformed provider answer counts as unavailable. On the email-bound form only (the instance-ID form is a self-installed path and is not gated), `POST /api/setup/admin-password` takes `registration_terms_version` and, after the claim and every password/email check but before the claim is taken, re-reads the provider's CURRENT version (the cache is bypassed): missing → 400 `registration_terms_required`, different → 409 `registration_terms_changed` (each with the current `version`), provider unreachable → 503 `registration_terms_unavailable` (`retryable: true`). Every refusal leaves the claim file untouched and writes nothing. On success the acceptance `{"version", "accepted_at", "ip"}` (`ip` = the address this instance saw, ≤64 chars) is written to the `registration_terms_acceptance` setting before the admin row (a failed write is a 503 with the claim put back), and the provider's module reads it with `recorded_acceptance()` to report it onward. On that same path the setup admin is recorded as having accepted the instance's own terms of use (`terms_service.accept`, `door="setup"`) for the version in force at setup, so they are not shown that page; people invited later still are, and a later instance-terms version asks the admin again. That record never fails setup. **Usage sharing with the terms (trinity-enterprise#1403):** a provider's terms may carry `usage_sharing_on_accept: true` (only a literal `true`; anything else reads `false` and never makes the terms unavailable), for a version whose text says accepting it switches usage sharing on. Completing setup with such terms accepted calls `telemetry_sharing_service.switch_on_with_terms(admin, via="registration_terms")`, which is the Settings switch turned on — `set_consent(True)`, the `telemetry_sharing_consent` audit line with `via`, the backfill share — but only for an operator who never chose: the kill switch (`DO_NOT_TRACK` / `TELEMETRY_SHARING_ENABLED=false`) wins, an install already sharing is left as it is, and a refusal on record (`has_opted_out()`, trinity-enterprise#1397) is never overridden. Settings → Usage sharing then reads it on and the first-run sharing step does not ask. Terms without the flag, no provider, and the instance-ID form leave sharing as it was; a failure here never fails setup.

    **Provisioner contract** (binding; the provisioner and the link sender build from this text):

    | | Claim (`email-bound` form) |
    |---|---|
    | Host path | `${TRINITY_DATA_PATH}/setup-claim` (default `./trinity-data/setup-claim`); the backend reads it as `/data/setup-claim`. Read on every request, never cached: a write takes effect on the next request, with no restart and no API call |
    | Owner / mode | `1000:1000`, `0600`, a regular file (never a symlink) |
    | Content | One line: `email-bound:<secret>` and an optional trailing `\n`. `<secret>` is exactly 64 lowercase hex characters (32 random bytes, e.g. `secrets.token_hex(32)`). Any other line starting `email-bound:` refuses every setup (fail closed) |
    | Write | Into the same directory: remove any `setup-claim.tmp`, create it exclusively (`O_EXCL` / `set -C`) under `umask 077`, `chown -h 1000:1000`, then `rename` (`mv -f`) onto `setup-claim`. Never edit the file in place |
    | Recycle | Replace the file by the same write with a new secret. The old link is refused from that moment. Only while `GET /api/setup/status` returns `setup_completed: false`; once it is `true` the file is gone and the instance is owned |
    | Removed by Trinity | Taken by rename on a passing request, deleted when setup succeeds, put back only if no newer claim was written meanwhile. Trinity never writes it |
    | Stray taken copy | A process killed between the take and the restore leaves the secret in a `setup-claim.<random>` file beside the claim, and every setup is refused until the provisioner writes a new claim. A recycle should remove stray `setup-claim.*` files |
    | `.env` marker | The install's `.env` carries `ADMIN_PASSWORD_SOURCE=instance-id` (blank `ADMIN_PASSWORD`) before `start.sh` runs. `start.sh`'s `provision_setup_claim` returns early when `.env` already records that line, so it never writes its own instance-ID claim and never stops on a cloud other than AWS |
    | Link | `https://<instance>/setup#claim=<code>&email=<url-encoded email>`. The fragment is the sent form: it never reaches a server. `/setup?claim=…&email=…` is accepted too. `https://` only |
    | Code | `hex(HMAC-SHA256(key = the secret's 32 raw bytes, msg = the email trimmed and lowercased, UTF-8))`: 64 lowercase hex characters |
    | Reference | `key = bytes.fromhex(secret)`<br>`msg = email.strip().lower().encode("utf-8")`<br>`code = hmac.new(key, msg, hashlib.sha256).hexdigest()` |
    | Test vector | secret `000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f`, email posted as ` Ada@Example.com ` (padded, mixed case), code `5c820b4a5aac8f31eb6741825bfecb8e97f00488d5edaed1ae2908c29d0b7e38`; the admin email is stored as `ada@example.com` (asserted by `tests/unit/test_ent1312_setup_link_claim.py`) |
- **Tests**: `tests/unit/test_2380_install_provenance.py`, `tests/unit/test_2380_provision_single_source.py` (the packer tree calls the installer and re-implements nothing, firewall order and no port list, the metadata DROP ahead of the bridge RETURNs, the Caddyfile's `ask` gate, the endpoint's exact-host match), `tests/unit/test_2380_installer_portability.py`, `tests/unit/test_2380_installer_release_pin.py`, `tests/unit/test_2281_marketplace_build_standard.py`, `tests/unit/test_2691_public_url_reachability.py`, `tests/unit/test_3004_aws_provision.py`, `tests/unit/test_3004_aws_packer.py`, `tests/unit/test_3004_aws_cfn.py`, `tests/unit/test_2692_private_network_access.py` (the matcher is the source address not the Host header, the whole-internet refusal, junk dropped rather than rendered, and the re-render phase that cannot re-stamp provenance) (the A-label round trip, the latch's write-once/never-raises contract, the refusal ordering ahead of the webhook re-point), `src/frontend/tests/unit/hardeningGuide.spec.js`, `src/frontend/tests/unit/firstRunSteps.spec.js`, `tests/unit/test_ent1312_setup_link_claim.py`, `tests/unit/test_ent1312_setup_nginx.py`, `tests/unit/test_ent1329_setup_registration_terms.py`, `tests/unit/test_ent1403_sharing_on_at_registration.py`, `src/frontend/tests/unit/setupPasswordLink.spec.js`, `src/frontend/tests/unit/setupLinkGuard.spec.js` (PROV-020)
- **Docs**: `.env.example` (marker + what it gates), `docs/DEPLOYMENT.md` (TLS postures, HOST-010, and Security Recommendations → the hardening walkthrough), `packer/digitalocean/README.md` (the two Packer phases, the firewall, the domain step), `docs/user-docs/guides/deploying/hardening.md` (#2692 — bare IP → domain → tunnel or private network, each stage with a verification step)
- **Flow**: `docs/memory/feature-flows/install-provenance.md`

### 8.11 Pre-Merge Alembic Head Watcher (#2533)
- **Status**: ✅ Implemented (2026-09-07) — OSS core, CI-only, **advisory by design**
- **GitHub Issue**: #2533 (follow-up to #2068, which built the guard this reuses unmodified); bounded by Invariant #3 (one head per version-line) and Invariant #9 (dual-track migrations)
- **Description**: #2526 merged carrying an Alembic head fork that **every pre-merge signal reported as clean**. The cause is not a checkout bug and must not be misdiagnosed as one: `schema-parity` runs `scripts/ci/check_alembic_heads.py` unconditionally, and `actions/checkout@v7` on a `pull_request` event already resolves `refs/pull/N/merge`, so the guard *was* testing the merge result and *was* correct. It was **stale** — that run happened 75 minutes before the competing revision landed on `dev`. GitHub recomputes `refs/pull/N/merge` when the base advances but does **not** re-trigger workflows, so the last green run describes a base that no longer exists while the PR reads "mergeable, all checks green". This watcher re-evaluates open migration PRs against the **live** `dev` tip.
- **Requirements**:
  - **HEADW-001** (the class, and its honest size): staleness is true of **every** check, not this guard. Alembic is where it is silent and expensive, because the two revision files never conflict textually — different filenames, each individually valid, the defect existing only in the *relationship* — so git reports a clean merge and `alembic upgrade head`, being singular and resolving its target **before** applying anything, then applies **zero** revisions on PostgreSQL: every revision merged since the fork stops arriving, not only the one that forked. Detection already exists **post-merge** (`schema-parity` also runs on push to `dev`, and `deploy` runs migrations at boot), so the cost of the gap is a broken `dev` until someone notices. That bounds the fix to one small advisory workflow and is why the complete fixes — a GitHub merge queue, or "require branches to be up to date before merging" — were priced out on merge-rate cost rather than adopted. Both are repository settings, not code.
  - **HEADW-002** (a cron is not the precise trigger; a push to `dev` is): the staleness window opens at exactly one moment — `dev` gains a revision. A PR opened or pushed *after* that gets a fresh `pull_request` run of its own; only a PR that was already green when `dev` moved is invalidated. So `.github/workflows/alembic-head-watch.yml` is primarily triggered by `push: branches: [dev], paths: ['src/backend/migrations/versions/**']`, which fires ~0–3 times a day within a minute of the event, and `schedule: '17 */6 * * *'` is a **backstop for a dropped run**, not the mechanism. Stated because it is invisible otherwise: `schedule:` fires **only from the default branch** (`main`), so the cron arm is dormant until the file reaches `main` at a release cut — the push arm is live the moment it merges to `dev`.
  - **HEADW-003** (the merge is in-memory and structurally cannot push): `git merge-tree --write-tree` "does not make any new commits and does not read from or write to either the working tree or index" (git's own documentation), and its exit contract is close to the one this needs — **0 = clean, 1 = conflicts, anything else = error** — which distinguishes "this PR conflicts" from "the infrastructure failed" natively, with none of the `--diff-filter=U` heuristic that `backend-unit-nightly.yml` got wrong in #1941, where the detector's output became independent of its input and flagged 9/9 open PRs. **Exit 1 is overloaded, and the documented contract alone is not enough**: measured on git 2.50.1, an unresolvable ref *also* exits 1, with empty stdout, while a real conflict exits 1 with the merged tree's OID on stdout line 1. Reading exit 1 as "conflict" therefore answers an infrastructure fault by telling an innocent author their PR conflicts with `dev`, so the tree OID — not the exit code alone — is the discriminator, and merge-tree's streams are captured to **files** rather than a pipe (`tree=$(… | head -1); rc=$?` reads merge-tree's status only while `pipefail` happens to be set, and losing it publishes a **green** status for a conflicting PR that was never evaluated). A conflicting PR shows **zero** checks anyway (`refs/pull/N/merge` cannot be computed), so the watcher reports "cannot evaluate", never a verdict. The merged version files are extracted with `git archive` into a temp dir; extracted **symlinks are deleted** before anything reads the tree (the guard `read_text()`s every `*.py` it globs, and a link at an unbounded source can hang or OOM a job holding write scopes), **parsing** is capped at 500 revision files — the tree is already on disk by then and bounded by the repo itself, so this bounds parse time, not extraction — and the job at `timeout-minutes: 10`.
  - **HEADW-004** (the #2068 guard is reused **unmodified**, enterprise arm included): `scripts/ci/check_alembic_heads.py` already fits by contract — positional version directories, graph read by `ast.parse` and never by importing, a tuple `down_revision` contributing every parent, a loud skip on an absent or empty directory, and fail-closed when revision files exist but none parses. `src/backend/enterprise` is a **gitlink**, so the archive of its version path cannot resolve on public CI; that directory is simply left uncreated and the guard prints its own `version directory absent … skipped` line — byte-for-byte the behaviour `schema-parity` has today, and never a failure. Editing the guard to serve the watcher would break the property that makes it cheap enough to run per PR.
  - **HEADW-005** (a forked `dev` suppresses every PR verdict): the guard runs against `dev`'s own tree first. If `dev` is *already* multi-head, the run emits `::error::` and exits **without touching any PR** — smearing blame across every open migration PR would reproduce #1941's defect in a second workflow. `schema-parity`'s push-on-`dev` run is already red in that state; this one stays quiet rather than adding noise to the wrong PRs.
  - **HEADW-006** (reporting is idempotent in both directions, and absence of a verdict is its own state): one verdict drives two surfaces — a commit status `alembic-head-watch` on the PR head, which is the alarm where someone clicks Merge, and one marker-keyed sticky comment (`<!-- alembic-head-watch -->`), which is the diagnosis: which heads, where they fork, what to rechain off, quoted from the guard's own output. The sticky is created **only on bad news**, edited in place, edited to a resolved body when it clears, skipped when unchanged — compared with the **run id normalised away**, since the footer carries this run's URL and a literal comparison would never be equal, making the skip dead code and rewriting a flagged PR's comment on every sweep — and found with a **bot-author filter** (without it a user comment quoting the marker matches and `updateComment` 403s — a lesson `backend-unit-nightly.yml` already paid for). Every *evaluated* PR gets a status each run, so there is no remove path to get wrong; a `conflict` or `unknown` outcome writes **nothing** rather than posting `success`, because a false all-clear on a check that never ran is the #2029 failure and nothing corrects it. The status and the comment are **separate signals with separate failure domains** and are published under separate error handling: sharing one meant a throwing status call skipped the comment entirely, so on `fork` — the one outcome the watcher exists to be seen on — the human could see nothing while the run passed. When a `fork` or `conflict` publishes **neither**, the run fails: bad news that reached nobody is the same as no run at all (#2462).
  - **HEADW-007** (advisory is a stated property, not a shortcoming): the status is never a required context, so an infra hiccup cannot brick a merge the way a stuck required context would — the `pg-migrations.yml` precedent, made explicit in this workflow's own header the way #2068 wrote its rationale. The header also states what this does **not** cover: every other check is equally stale, and this addresses the Alembic single-head class only.
  - **HEADW-008** (one job, and why that is not a weakened copy of the nightly): `backend-unit-nightly.yml` splits `discover → test → comment` because it runs **pytest on PR code**, which must never share a job with a write-capable token. That constraint does not exist here — the workspace the guard runs in is `dev` only and a PR's revision files are never checked out into it, `merge-tree` touches neither working tree nor index, and the only PR bytes on disk are Alembic revision files read by `ast.parse`, which the guard's docstring pins as never imported and never executed. **No PR-authored code runs**, so `pull-requests: write` is safe in the same job; `persist-credentials: false` on the checkout is the belt. The checkout pins `ref: dev` deliberately rather than `github.sha`: the guard applied must be the one `dev` enforces, not the one a PR proposes, and script and merge base then come from one commit by construction.
  - **HEADW-009** (the workflow proves itself, forever): `workflow_dispatch` cannot reach a workflow that exists only on a feature branch — GitHub resolves dispatchable workflows from the default branch — so a change to this file would otherwise be unverifiable until after it merged. A `pull_request` arm path-filtered to the workflow's own files runs the **whole** path (discover → fetch → merge-tree → archive → guard → verdict → step summary) in **dry-run**, posting nothing. It is fork-safe by construction, since a fork PR's read-only `GITHUB_TOKEN` is never asked to write, and it re-proves the path on every future edit rather than once. **It also has to run the module *this PR* proposes**: the verdict module is `require()`d from the workspace, and the workspace is `dev`, so a self-test that only ever loaded dev's copy would never exercise the change it exists to rehearse — and on the PR that *adds* the file it could not start at all. A second, **sparse** checkout of `scripts/ci` into a side path supplies it, gated on the `pull_request` event **and** a same-repo head, so a fork keeps dev's copy and "no PR-authored code runs" stays true verbatim for the untrusted case (`DRY_RUN` and a fork's read-only token are two further independent belts). The **python guard** is never sourced this way — it is the assertion `dev` enforces, and a PR must not be able to edit the check applied to itself.
  - **HEADW-010** (the verdict logic is a module a test can execute): the status/comment decision lives in `scripts/ci/alembic-head-verdict.js` as CommonJS — `actions/github-script` loads it under `require()`, so an ESM export is unloadable by its only caller, and it would fail at run time in the job that posts. Inline `github-script` bodies cannot be unit-tested, and this is the one path that can publish a green tick for a check that never ran.
  - **HEADW-011** (everything the comment renders is attacker-controlled): the heads and the quoted guard text are read out of the **PR's own** revision files, and on a public repo that means any fork author chooses them — `revision = "<any string>"`, and the filename is whatever was committed — while the result is posted as a comment carrying `github-actions[bot]`'s voice. Two renderings therefore treat those values as hostile. The `alembic merge` suggestion is a command a maintainer is invited to **paste into a shell**, and `parseGuardOutput` captures `\S+`, which includes `$(…)`; an id is only interpolated into it when it matches `^[A-Za-z0-9._-]{1,255}$` (Alembic's own width, Invariant #3), and otherwise the line degrades to the generic `<head-a> <head-b>` placeholder — nothing diagnostic is lost, because the verbatim guard output above it still names the real ids. And the block quoting that output opens with **one backtick more than the longest run inside it**: CommonMark closes a fenced block on the first line whose backtick run is at least as long as the opening one, so a hard-coded ``` fence lets an id carrying a newline plus ``` escape into the comment as live markdown — enough to forge reassuring prose inside a comment that reads as the bot's. Neither is remote code execution on the runner (the revision files are only ever `ast.parse`d, HEADW-008) — both are the comment being made to say something its author did not write.
- **Tests**: `tests/unit/test_2533_alembic_head_watch.py` (static guards over the workflow in the shape of `test_1941_nightly_merge_depth.py` / `test_2462_nightly_budget.py`, plus a behavioural test that executes the verdict module under `node`); `tests/unit/test_2068_alembic_heads_guard.py` (unchanged — the regression lock on the reused guard)


### 8.12 Self-Hosted Update Command (#3007)
- **Status**: 🟡 Partially implemented (2026-10-15; see Deferred) — OSS core, no entitlement gate (routing ruling on the issue: the self-hoster upgrade path is inherently open-source)
- **GitHub Issue**: #3007; builds on §8.9 (#2280 hosted install), #2528 (supported compose file sets), §8.2a (#2216 automatic backups), #2578/#2246 (enterprise pin read off the deployed ref)
- **Description**: Upgrading a self-hosted instance had no single entry point. The documented step (`./scripts/deploy/start.sh`) has no production mode, so on a source-built host it either refuses (#2528) or, at older tags, recreated the backend from the dev file set **without** `docker-compose.prod.enterprise.yml` — an entitled instance silently booted OSS-only. Every available probe ran against `localhost` or the container, so a change in how a service is **published** (#2280 made `FRONTEND_PORT` live after months of being inert) shipped a 502 admin UI behind a green `/health`. `scripts/deploy/update.sh` (and its `trinity update` CLI front door) is the one command for the whole path.
- **Requirements**:
  - **UPD-001** (delivery shape is detected, never assumed and never asked): the shape — `dev`, `prod`, `prod-enterprise`, `hosted` — is read from the running backend container's own `com.docker.compose.project.config_files` label, i.e. the exact file set it was started with. Only when no backend container exists does it fall back to on-disk evidence (bind-mounted database vs dev volume, a `TRINITY_IMAGE_TAG` pin); an ambiguous host is **refused** with the evidence named, and `--shape` is the explicit override. Every compose call of the run uses the file set derived from the shape — a source-built production host with the enterprise tree populated always gets `-f docker-compose.prod.yml -f docker-compose.prod.enterprise.yml`, and a host whose running backend lacks the overlay while the tree is populated is reported and brought back onto it.
  - **UPD-002** (preflight fails before anything is touched): Docker reachable; `.env` present; `CREDENTIAL_ENCRYPTION_KEY` set (the ent#435 migration refuses to boot without it when cleartext secrets exist — discovered at boot, the instance is already down); tracked files clean (a checkout over local edits fails mid-run); free disk at or above `TRINITY_UPDATE_MIN_FREE_GB` (default 5); the target ref resolves; the current compose file set renders; and on `prod-enterprise` the enterprise pin **recorded by the target ref** is present in (or fetchable into) the local enterprise checkout, which must itself be clean. A failure exits non-zero with the reason and the remedy, having changed no container, image, checkout or `.env`. `--check` runs exactly this and stops.
  - **UPD-003** (a published-port change is caught before containers move): after the target ref is checked out — and before any image is built or container recreated — the target file set is rendered (`docker compose config`) and every service's published `HostIp:HostPort` bindings are compared with the running container's. A binding removed or re-addressed (the `FRONTEND_PORT` class, or `0.0.0.0:80` → `127.0.0.1:80`) restores the previous checkout and stops, naming the service and both sets, unless `--accept-port-change` is passed. A binding that is only **added** warns and proceeds: nothing that works today stops working.
  - **UPD-004** (the enterprise pin comes from the deployed ref): on `prod-enterprise` the enterprise tree is checked out at `git rev-parse <target>:src/backend/enterprise` — never at a pin printed in release notes — and after the restart the backend's boot log must carry `Trinity Enterprise modules registered` (the #2068 CI-grep string). Its absence, or `registration FAILED`, fails the update.
  - **UPD-005** (backup before change): a pre-update database copy is taken through the **running** backend container (`scripts/deploy/update-db.py backup`, piped into `docker exec`) before the checkout moves. SQLite: an online `sqlite3` backup, `PRAGMA quick_check`-verified, written to `<data>/backups/pre-migration-<UTC>.db` — the #2216 artifact name, so the existing prune reclaims it; stdlib only, so it also runs inside backends that pre-date #2216. PostgreSQL: a **fresh** `pg_dump -Fc` on **every** update (the nightly artifact is day-keyed — reusing it would hand rollback a copy hours older than the update), PGDMP-verified, `0600`, renamed into `<data>/backups/pre-update-<UTC>.dump`; `pre-update-*.dump` is added to `db/backup_primitives.ARTIFACT_PATTERNS`, so the one retention prune (retention days + newest 3) governs it — no second policy. The URL goes through the #2216 service's own `_pg_conninfo_and_password` (driver suffix dropped, password via `PGPASSWORD`, never argv). A failed backup stops the update; `--skip-backup` is the explicit waiver.
  - **UPD-006** (images and the agent base): source shapes rebuild `backend frontend mcp-server scheduler` with the #926 provenance build args, and rebuild the agent base image only when the pulled range touched `docker/base-image/` (a no-op rebuild costs minutes); `--rebuild-base` forces it, `--skip-base-image` suppresses it. Hosted delegates to `start.sh --hosted --unattended` after writing the target tag to `.env` and checking out the matching tag, so the compose file and the images agree (#2901); a hosted install refuses a branch target, since images exist per release tag.
  - **UPD-007** (success is defined by the published URL): after `/health` answers, the update loads the **published** URL — `--url`, else `FRONTEND_URL` from `.env`, else `http://localhost:${FRONTEND_PORT:-80}` (said so in the report) — and requires: HTTP 200 with real HTML, one hashed `/assets/` bundle referenced by that HTML answering 200, and `/api/auth/mode` answering JSON through the same origin (the API through the same proxy). On the `dev` shape the frontend is the Vite dev server, which serves no built bundle: there the HTML must instead reference the dev entry module `/src/main.js`, and that module must answer 200 (#4934); every other shape still requires the hashed bundle. During an update this is polled to a deadline (`TRINITY_UPDATE_PUBLISHED_TIMEOUT`, 120 s), because a recreated frontend is not listening yet when `up` returns; only the verdict at the deadline counts. `--verify` runs this alone, one attempt.
  - **UPD-008** (rollback is recorded, offered, and never crosses a migration with code alone): before anything moves, the previous commit, enterprise pin, image tag, shape, backup path **and schema position** are written to `${TRINITY_UPDATE_STATE_DIR:-~/.trinity/update}/<project>.env`. The schema position is a hash over every migration the database records (`update-db.py schema`: SQLite `schema_migrations` + `enterprise_schema_migrations` rows when present; PostgreSQL `alembic_version` plus the private track's version tables when present, via `psql`, where a probe that cannot answer fails the read rather than shrinking the hash), so it moves exactly when a migration ran and not on ordinary writes. A failure after containers changed prints `update.sh --rollback` and, on a terminal without `--yes`, offers it. `--rollback` re-reads the position through the live backend: equal → the code (and enterprise tree, and hosted tag) return to the recorded version and are rebuilt and re-verified, with the database untouched; **different, unreadable, or never recorded → it refuses** (unknown is treated as moved — `"" == ""` must not pass), names the pre-update backup and prints the exact steps — stop `backend scheduler`, restore inside a one-off backend container with the same `/data` mount (SQLite: keep the live file and its `-wal`/`-shm` as `trinity.db.before-rollback*`, drop the originals and `-journal`, copy the backup in; PostgreSQL: `DROP SCHEMA public CASCADE; CREATE SCHEMA public`, then `pg_restore --no-owner` of the dump, since `--clean` drops only what the dump holds and would leave the newer migrations' tables behind), then `update.sh --rollback --db-restored`. The database is **never** restored automatically: a restore discards every write made since the backup, and that is the operator's decision. Rollback refuses local edits to tracked files before moving anything and proves `HEAD` (and the enterprise tree's `HEAD`) reached the recorded commits before rebuilding; a checkout that did not land stops there. A hosted install's rollback target is a **concrete** image tag: `latest` or no tag names the new release after the update, so the version is read off the running image's label (accepted only as a release this checkout knows), and with none the update warns and the rollback refuses. When `start.sh --hosted` fails mid-update the operator is pointed at `--rollback`, which checks the schema, never at `start.sh --hosted` again.
  - **UPD-010** (never backwards by accident; first update of an older install): a target that is an ancestor of the current checkout is refused in preflight unless `--allow-downgrade` is passed, because the default target is the newest non-pre-release tag and an install on a release candidate or past it would otherwise move back. An install older than this command runs a copy from outside the checkout with `--dir <checkout>` (`git show <tag>:scripts/deploy/{update.sh,update-db.py}`): an untracked copy in place would collide with the target's tracked files at checkout.
  - **UPD-009** (`trinity update` is a front door, not a second implementation): the CLI command locates a Trinity checkout (`--dir`, else `TRINITY_HOME`, else the current directory) and runs that checkout's `scripts/deploy/update.sh` with the remaining arguments, exiting with its status. It refuses, naming what it looked for, when the directory is not a checkout.
- **Deferred (tracked on #3007)**: recreating the agent fleet with a per-agent running-execution guard; `trinity doctor`; release notes naming semantically-changed config keys (a release-process change, not code here).
- **Tests**: `tests/unit/test_3007_update_command.py` (executes `update.sh` under `bash` against stub `docker`/`curl` and a real throwaway git repository; `update-db.py` against a real SQLite file and fake `pg_dump`/`psql`; the printed SQLite restore payload executed against a temp `/data`; the CLI locator). `update.sh` is `shellcheck`-clean at every severity.

---

### 8.13 Marketplace Snapshot Release Flow (trinity-enterprise#1094)
- **Status**: 🟡 Partial — scripts and gate landed; a real submit has not run through them.
- **GitHub Issue**: abilityai/trinity-enterprise#1094
- **Description**: A release run builds, tests and submits the DigitalOcean 1-Click snapshot from the operator's machine (`packer/digitalocean/scripts/`).
- **Key Features**:
  - **MKT-001**: A Packer build never submits. `mp-build.sh` prints a snapshot ID; `mp-submit.sh <snapshot-id>` is the only submit path.
  - **MKT-002**: `boot-check.sh` tests a real droplet from the snapshot end to end and destroys it on every trappable exit. A check that cannot run is a failure. The droplet powers itself off 45 minutes after first boot finishes. Every run removes the snapshot's earlier pass, so the newest result decides. Port probes run from a second droplet on the same run tag, with 443 and an unused port as controls, because a local network can answer TCP itself.
  - **MKT-003**: `mp-submit.sh` refuses a snapshot without a boot-check pass record, and refuses unless `mp-status.sh` exits 0. Submission needs operator confirmation in the release run.
  - **MKT-004**: `mp-status.sh` separates clear (0), queued (3), rejected or unknown (4) and API failure (1). A queued listing keeps the snapshot for a later submit without a rebuild.
  - **MKT-005**: A failed build deletes only its own run-tagged droplet. Tokens and generated passwords stay out of argv.
  - **MKT-006** (AWS, trinity-enterprise#710): the same three rules hold for the AMI. The Packer build never submits. `packer/aws/scripts/boot-check.sh <ami-id> <tag>` creates a stack from `trinity.cfn.yaml`, proves `/setup` refuses a wrong instance ID and accepts the right one, checks the security group's rules, the `aws-marketplace` provenance and that containers cannot reach the metadata service while the host can, then deletes the stack and its key pair on every trappable exit. `packer/aws/scripts/mp-submit.sh <ami-id>` refuses an AMI without a pass record, sends a dry run unless `TRINITY_AWS_SUBMIT=apply`, and titles the version with the tag the boot check recorded. The checks common to both clouds live once, in `packer/digitalocean/scripts/boot-lib.sh`.

### 8.14 Add-on Surface (ADDON-001)

**Why.** Operators run companion services next to Trinity (security layers, policy gateways, cost guards). Each one
today needs its own dashboard or a reverse-proxy CSS injection to show anything inside Trinity, and none of them can
offer a settings form. Trinity should give an installed add-on one supported place in the UI — without running the
add-on's code in the browser and without widening what the backend can reach.

**Status:** In progress.

**Requirements**

1. **Registration by file.** An add-on is installed when a JSON manifest is present in the add-ons directory
   (`TRINITY_ADDONS_DIR`, default `/etc/trinity/addons.d`, read-only bind mount). No directory or no manifest
   means no add-on and no UI change. Trust root: whoever can write that host directory (the same person who can edit
   the compose files). There is no API that registers an add-on.
2. **Strict manifest.** `manifest_version` 1; `id` (`^[a-z][a-z0-9-]{1,31}$`), `name`, `version`,
   `description`, `icon` (from a fixed set), `base_url`, optional `token_file`, `nav`, `panels`, `settings`,
   `actions`. Unknown keys, wrong types, over-long strings and over-long lists are refused. A refused manifest is
   not loaded and is listed to admins with the file name and the reason. Two manifests with the same `id`: the
   first by file name loads, the second is refused. At most 20 manifests of at most 64 KiB each.
3. **The add-on supplies data, Trinity draws it.** A panel is a list of blocks in the agent-canvas vocabulary
   (`kpi`, `table`, `timeline`, `markdown`, `chart`, `diagram`, `json`), validated with the canvas block
   model and rendered by the canvas block renderer. `html` and `image` are refused for add-ons (no markup and no
   third-party fetches). No add-on JavaScript, CSS or iframe ever reaches the browser.
4. **Settings from a declared schema.** `settings.schema` is a JSON-Schema subset (an object of `string`,
   `boolean`, `integer` and `number` properties with `title`, `description`, `enum`, `minimum`, `maximum`,
   `maxLength`, `default`, `readOnly`; `required`). Other keywords are refused at load. The UI renders the form
   from it; the backend validates every write against it (unknown key, wrong type, out of range, read-only key:
   422 naming the field) before forwarding.
5. **Actions.** An add-on may declare named actions (`POST` to a declared path). An action marked `danger` must
   declare `confirm_text`; the backend refuses it unless the request carries exactly that text, and the UI asks for
   it to be typed.
6. **Backend proxy, allowlisted.** The browser talks only to `/api/addons/...`; the backend calls the add-on. The
   target is built only from the manifest: `base_url` must be `http://<single-label host>[:port]` (a Docker
   service name: no dots, no IP literal, no `localhost`, not one of Trinity's own service or `trinity-` container names, no userinfo, path,
   query or fragment), and the path is the declared `path` of the panel, settings or action named in the route —
   nothing from the request is joined into the URL. At call time the host must resolve only to private addresses
   (not loopback, link-local or public), and the request goes to the resolved address with the `Host` header set,
   so a DNS answer cannot change between the check and the call. Redirects are not followed, the proxy ignores
   `HTTP(S)_PROXY`, the timeout is 5 s, the response must be JSON and at most 1 MiB. An unreachable or misbehaving
   add-on is a 502 that names the problem, never a crash of the page.
7. **Admin-only.** Every `/api/addons` route is `require_admin` (so agent keys and connector keys are refused).
   The Settings tab and the nav entry render only for a verified admin.
8. **Audited.** Each settings write and each action is written to the platform audit log
   (`configuration` / `addon_settings_change`, `addon_action`) with the add-on id, the keys written (never the
   values) or the action id, and the add-on's answer status. The proxy sends the add-on `X-Trinity-Actor` (the
   admin's username) so its own log can attribute the change, and `Authorization: Bearer <token>` read from
   `token_file` (a file name inside the add-ons directory) when one is declared.
9. **Placement.** Settings › Add-ons lists installed add-ons (and refused manifests) and holds each add-on's settings
   form; the tab is hidden when nothing is installed. An add-on that declares `nav` also gets a top-level page
   `/addons/<id>` (panels, actions, settings) and a nav link after the built-in links, which collapses into the
   priority+ overflow first.
10. **No schema change, no MCP tool.** Manifests are files and settings belong to the add-on, so there is no table.
    The router declares `# mcp: none` — settings writes and actions are grants (human-only), and panel reads are UI
    rendering of data the add-on already exposes on its own.

**Out of scope (v1):** non-admin viewers, add-on push updates (panels refresh on a timer or on demand), add-ons on a
remote host, add-on-provided icons or styles.

Feature flow: [addon-surface.md](../feature-flows/addon-surface.md).

### 8.15 Add-on Framework — versioned hooks and integration points (ADDON-002)

**Why.** ADDON-001 gave an add-on a page. Guardrail add-ons also need to see what the platform does, to stop
something before it happens, to give agents a governed tool, to publish findings where operators already look, and
to pull an emergency stop — each through a contract Trinity versions and an admin grants, not through log scraping,
Docker wrappers or shared admin keys.

**Status:** In progress.

**Requirements**

1. **Manifest v2.** `manifest_version` 2 accepts every v1 field plus `trinity_version`, `health`, `events`,
   `policy_hooks`, `agent_tools`, `agent_panels`, `reports` and `platform`. v1 stays accepted unchanged; a v1
   manifest carrying a v2 field, or a manifest version higher than Trinity knows, is refused with the reason.
2. **Admin grant bound to a fingerprint.** A v2 add-on that declares any capability (`events`, `policy_hooks`,
   `agent_tools`, `reports`, `platform`) starts `pending_approval` and does nothing until an admin enables it.
   The grant records a fingerprint of the declared capabilities; a manifest that changes them is `approval_stale`
   (inert) until re-approved. v1 and capability-free v2 add-ons are enabled by default; an admin can disable any
   add-on. Grants live in one reserved `system_settings` row (no table); every grant change is audited.
3. **Compatibility.** `trinity_version` (comparators over `MAJOR.MINOR.PATCH`) outside the running version makes
   the add-on `incompatible`: listed with the reason, cannot be enabled. An unknown running version is compatible.
4. **Health.** An add-on may declare a health path; Trinity polls it on demand (cached per interval) and shows
   `ok` / `degraded` / `down` and an optional compliance status. Health never changes whether a hook is consulted.
5. **Add-on identity.** An add-on calls Trinity only on `/api/addon-api/v1/*`, as `addon:<id>`, with a key derived
   from its token file (HMAC, constant-time compare). Scopes come only from granted capabilities
   (`reports.publish`, `platform.emergency_stop`). The add-on principal never passes `get_current_user`, so no
   user, owner or admin gate can accept it. Every inbound call is audited with the add-on id.
6. **Events.** An enabled add-on subscribed to catalogue types (`audit.recorded`, `agent.started`,
   `execution.finished`; `ask.created` and `attention.raised` are contract-only) receives signed POSTs
   (HMAC-SHA256 over timestamp and body, derived key). Publishing never blocks or raises; each add-on has a bounded
   queue (oldest dropped), 3 retries with backoff, 5 s per attempt, counters shown to admins. Best-effort, not
   durable; the audit log is the record.
7. **Policy hooks.** Named sites: `agent.start` and `channel.outbound` are wired; `execution.dispatch` and
   `credentials.inject` are contract-only and the dispatcher answers `no_hook_site` for them. Each hook declares a
   timeout (≤ 3 s) and a failure mode; security sites default to fail-closed unless an admin explicitly sets
   fail-open. Decisions are `allow` / `deny` / `annotate` (no mutation); the first deny wins. Denies, failures,
   annotations and every `agent.start` decision are audited. Each hook runs in a mode the admin picks at approval:
   `observe` (the default for a new approval) records the decision and an annotation in the audit log and the UI,
   never blocks, and treats timeouts and errors as allow; `enforce` is an explicit admin choice. The modes are part
   of the approval fingerprint, so a change needs re-approval, and Settings › Add-ons shows them with a toggle.
8. **Agent tools.** An add-on may declare tools; an agent principal lists and calls them through
   `/api/addon-tools` and the MCP tools `list_addon_tools` / `call_addon_tool`. Arguments are validated against
   the declared schema; the add-on receives the verified agent name; the agent's tool access profile applies; every
   call is audited (no argument values).
9. **Per-agent panels.** An add-on may declare agent panels; admins see them in an Add-ons tab on the agent page.
   The agent name travels as a header, never in the URL.
10. **Reports and emergency stop.** With `reports.publish` an add-on publishes a report onto an existing agent
    (`report_type` prefixed `addon.<id>.`). With `platform.emergency_stop` it runs the same emergency stop as the
    admin route, rate-limited to one per 60 s, audited with its reason; there is no inbound resume.
11. **ADDON-001 properties hold.** Every outbound call uses the ADDON-001 proxy (manifest-built URL, private
    single-label host, pinned address, no redirects, 5 s, 1 MiB); no add-on code reaches the browser.

**Out of scope:** durable event delivery, a mutate decision for hooks, Operations/Dashboard widgets (no widget host
exists), add-on-contributed skill or template sources (skill sources already cover it), add-ons on remote hosts.

Feature flow: [addon-framework.md](../feature-flows/addon-framework.md).

## 12. Platform Operations

### 12.1 Internal System Agent
- **Status**: ✅ Implemented (2025-12-20)
- **Description**: Auto-deployed platform orchestrator (`trinity-system`)
- **Key Features**: Deletion-protected, system-scoped MCP key, permission bypass, ops commands
- **Flow**: `docs/memory/feature-flows/internal-system-agent.md`

### 12.2 System Agent Operations Scope
- **Status**: ✅ Implemented (2025-12-20)
- **Description**: Fleet ops, health monitoring, schedule control, emergency stop
- **Key Features**: `/ops/*` slash commands, configurable thresholds
- **Guiding Principle**: "The system agent manages the orchestra, not the music."

### 12.3 Web Terminal for System Agent
- **Status**: ✅ Implemented (2025-12-25)
- **Description**: Admin-only browser terminal for System Agent
- **Flow**: `docs/memory/feature-flows/web-terminal.md`

### 12.4 System Agent UI Page
- **Status**: ✅ Implemented (2025-12-20)
- **Description**: Admin-only `/system-agent` page with fleet overview and operations console
- **Key Features**: Fleet cards, Emergency Stop, Restart All, Pause/Resume Schedules
- **Flow**: `docs/memory/feature-flows/system-agent-ui.md`

### 12.5 OpenTelemetry Integration
- **Status**: ✅ Implemented (2025-12-20, extended 2026-04-14)
- **Description**: OTel metrics export from Claude Code agents + backend distributed tracing
- **Key Features**: Cost, tokens, productivity metrics in Dashboard; trace_id in logs for multi-agent request correlation (RELIABILITY-002)
- **Flow**: `docs/memory/feature-flows/opentelemetry-integration.md`

### 12.6 System-Wide Trinity Prompt
- **Status**: ✅ Implemented (2025-12-14, refactored 2026-03-15 Issue #136)
- **Description**: Admin-configurable prompt injected at runtime via `--append-system-prompt` on every Claude Code invocation
- **Flow**: `docs/memory/feature-flows/system-wide-trinity-prompt.md`

### 12.6.1 Execution Context Injection (#171)
- **Status**: ✅ Implemented (2026-04-14)
- **Description**: Dynamic per-invocation `## Execution Context` block appended to every agent system prompt so agents can self-calibrate. Carries mode (chat vs autonomous task), trigger source, model, timeout budget, own name, permitted collaborators, schedule metadata, and timestamp.
- **Key Features**:
  - Single composition seam (`platform_prompt_service.compose_system_prompt`) for all invocation paths (chat / task / schedule / mcp / agent-to-agent / fan-out / paid / public)
  - Behavioral guidance per mode: chat mode permits clarifying questions; task mode enforces execute-to-completion
  - User-controlled metadata (schedule name, MCP key name) sanitized before rendering — strips control chars, backticks, and markdown heading markers, caps length — to prevent prompt-injection via metadata fields
  - Builder failures never fail a request: always falls back to the base platform prompt
  - Operator kill-switch via `trinity_execution_context_enabled` setting (default enabled)
- **Flow**: `docs/memory/feature-flows/execution-context-injection.md`

### 12.6.2 Role Assignments in the Execution Context (trinity-enterprise#500)
- **Status**: ✅ Seam implemented (2026-09-07)
- **Description**: Four optional `ExecutionContext` fields — `primary_user_display`, `role_id`, `stakeholders`, `proactive_consent` — telling an agent *which human it primarily serves, which business role that person fills, who the other stakeholders are, and whether proactive contact is on file*. The record itself is supplied by a registered module through the OSS seam `services/assignment_provider.py`; the public build registers no provider, so every field stays `None` and the block renders exactly as it did before.
- **Key Features**:
  - Auto-filled by `compose_system_prompt` beside `collaborators` / `platform_url` — **zero call-site changes**, and the caller's context object is never mutated
  - Resolved as ONE provider call per composition, since all four fields come from one answer
  - The `replace` guard covers the new fields, so a caller that pre-fills `collaborators` AND `platform_url` still gets them (without that, the lines silently never render for exactly that caller)
  - **Display name, never an email.** The block reaches anonymous public-link and paid turns, so an address would be third-party PII in front of an outside audience — the answer contract has no email-shaped key at all
  - **Audience-scoped.** `triggered_by` is passed to the provider so it can suppress on an outside audience; a Workspace/portal turn is labelled `public`, so the outside set is `{public, paid}` with no third label. Fail-closed against a label nobody has thought of yet
  - **Consent is reported, not granted.** An assignment records who fills a role; permission to reach out lives on the separate `agent_sharing.allow_proactive` consent bit, so the line states the consent explicitly rather than leaving a bare name that reads as permission
  - **Consent has three states** (trinity-enterprise#817, operator ruling 2026-10-06): `agent_sharing.allow_proactive` NULL = not asked, 0 = declined, 1 = consented. A new share is written NULL; the Access toggle writes 0/1; the legacy DEFAULT-0 rows were moved to NULL (data migration on both tracks — the default wrote 0 for everyone). Only 1 allows an unprompted message, before and after. Read back as `proactive_consent` on shares, the Access list and every assignment row
  - **A shared companion serves the seat of the person each run is for** (trinity-enterprise#814, R26): `assignment_provider.resolve_served_seat(agent, email)` answers from that person's own assignment row, the agent's own seat when it holds one (holds wins), the primary's as the fallback — never raises. The prompt keeps its `Primary human` line and adds `Seat this run serves` only when the run serves a different seat (a chat user's `source_user_email`, or the Workspace stamp on the row — a scheduled brief's delivery address or a discussed-ask resume's addressee (trinity-enterprise#886) — which is never rendered; push and pull read it through one helper, `task_execution_service.served_person_for_row`); a seat decision (ent#638) is stamped with the served seat, and the agent's own `decided_by_role` is only the fallback. The one-primary rule, the primary display name and the `primary` address are unchanged
  - **The seats a canon defines** are read by `GET /api/agents/{name}/canon/roles` (`services/canon_roles_service.py`, OSS-core): each `<canon>/roles/*.yaml` with id, `title` and `updated`, from the agent's container, on the objectives read budget, every empty answer named. Assignment drift is **checked on read** against it — the row records the file's `updated` stamp when a seat is set; the roster compares (current / changed / missing / unknown with a reason / no_role). No background loop
  - **Consent is not reachability** (trinity-enterprise#1221): a fifth optional, bool-only key `proactive_reachable` (a non-bool is dropped, as for consent). With consent but an explicit `False`, the `Primary human` line says no channel reaches them and not to message them, instead of "proactive contact permitted". `None` — unknown, or a provider that predates the key — renders exactly as before. The answer comes from the send path's own `proactive_message_service.reachable_channels` (local reads only, no network), so the prompt and the send cannot disagree
  - Degrades to nothing on: no provider, a provider that raises, and a provider answering a malformed shape — the last needs its own check, because a `str` where a list was promised iterates into single characters and renders the WRONG prompt without raising
  - The `trinity_execution_context_enabled` kill-switch covers these lines too (they are inside the block, not beside it)
- **Flow**: `docs/memory/feature-flows/role-assignments.md`, `docs/memory/feature-flows/execution-context-injection.md`

### 12.7 Vector Memory
- **Status**: ❌ Removed (2025-12-24)
- **Reason**: Templates should define their own memory. Platform should not inject agent capabilities.

### 12.8 Agent Monitoring Service (MON-001)
- **Status**: ✅ Implemented (2026-02-23)
- **Requirement ID**: MON-001
- **Description**: Multi-layer health monitoring for agent fleet with real-time alerts
- **Key Features**:
  - Docker layer: Container status, CPU/memory, restart count, OOM detection
  - Network layer: Agent HTTP reachability with latency tracking
  - Business layer: Runtime availability, context usage, error rates
  - Real-time WebSocket updates for health state changes
  - Alert cooldowns to prevent notification spam
  - Fleet dashboard with health summary (admin-only)
  - 3 MCP tools: `get_fleet_health`, `get_agent_health`, `trigger_health_check`
  - Fleet health carries a per-agent git `sync` block and fleet `sync_summary` — an annotation that never changes `status` (trinity-enterprise#707; see `github.md` §11.19)
- **Status Levels**: healthy → degraded → unhealthy → critical → unknown
- **Flow**: `docs/memory/feature-flows/agent-monitoring.md`

### 12.8a Richer Agent `/health` Signal (#1020)
- **Status**: ✅ Implemented (2026-06-02)
- **GitHub Issue**: #1020
- **Description**: Promote the agent container's `/health` from `{status}` + ad-hoc diagnostics to a named, contractual signal the platform acts on — an incremental step toward `TARGET_ARCHITECTURE.md` §Agent Runtime.
- **Key Features**:
  - New top-level fields: `active_tasks` (concurrent executions across `/api/chat` + `/api/task`), `last_task_at` (ISO), `consecutive_failures` (reset on success, incremented on failure).
  - Counters tracked in `agent_server/state.py` (`record_task_start`/`record_task_finish`), wired at both execution chokepoints in `agent_server/routers/chat.py`. Thread-safe (concurrent tasks).
  - `consecutive_failures` is the signal the dispatch circuit breaker (#526) consumes; `last_task_at` powers liveness; both feed the heartbeat push (#307).
  - Backend `monitoring_service.py` reads `consecutive_failures`/`last_task_at` into `BusinessHealthCheck` (graceful `None` default for pre-#1020 agent images).
  - `mailbox_depth` intentionally NOT emitted — no agent-side mailbox until the actor model (#945); backend derives queue depth from `CapacityManager`.
  - Back-compat: existing `/health` keys unchanged; new keys additive.

### 12.9 Cleanup Service for Stuck Resources
- **Status**: ✅ Implemented (Updated 2026-09-22, Issue #2944)
- **Requirement ID**: CLEANUP-001
- **GitHub Issue**: #94, #129, #2433, #2944
- **Description**: Background service that automatically recovers stuck intermediate states via active watchdog reconciliation and passive stale detection
- **Key Features**:
  - **Active watchdog** (Issue #129): Reconciles DB execution state against agent process registries every 5 minutes
  - Orphan recovery: Executions marked "running" in DB but not found on agent are marked failed with descriptive error
  - **A finished turn's result is claimed, never failed over (#2944)**: the agent retains every
    sync terminal (`/api/task`, `/api/chat`) as the #1083 envelope and serves it at
    `GET /api/executions/{id}/result`; the watchdog (periodic + boot) asks for it before writing
    `failed` — for a row the agent reports as recently completed with no live dispatcher, and for
    a row absent everywhere — and applies it through `apply_result` with the result-callback's
    exact inputs (activity, breaker, slot). Claim gated on the record being ≥180 s old (a live
    dispatcher is not reliably `alive` between its POST returning and its CAS). A coded 404 lets
    the orphan string say "no retained result"; an old image's bare 404 keeps the #2433 path
    unchanged; a probe that could not be asked withholds the row for a cycle. Counted in
    `CleanupReport.results_recovered` (a recovery) / `result_claims_deferred` /
    `result_probe_deferred` (observability); WS event `result_recovered`. Not covered: the chat
    transcript surface of a recovered `/api/chat` row, and timeout-side loss (registered debt)
  - **Proof-of-life is two-sided (#2433)**: an admitted execution (row `running`, slot held) is an
    orphan only when the agent does not know it **and** no live backend dispatcher owns it. The
    agent side reports `executions` ∪ `recently_completed_ids` ∪ `pending_ids` (accepted at
    `/api/task` / `/api/chat` / the async spawn but not yet spawned); the backend side is the
    `agent_call_limiter` in-flight registry (in-process, exact) plus a cross-worker Redis marker
    `execution:inflight:{execution_id}` refreshed by one per-process task (60s TTL / 15s tick —
    liveness, not state: a dead worker's marker lapses and the row is recovered as before, so the
    #408 dead-coroutine class is unchanged). Read tri-state per sweep (one `MGET`): `alive` →
    withhold; `unknown` (Redis unreadable) → withhold while a dispatcher could still own the row
    (bounded by `inflight_max_age_seconds()`), never fail-open; `absent` → orphan. Applied at the
    periodic watchdog, the Phase-3 slot re-verify and the startup recovery. Withheld rows are
    counted in `CleanupReport.dispatch_inflight_skipped` (observability, not a recovery) and logged
    once per agent per cycle
  - A parked call is **re-anchored at dispatch** (#2433): a park of ≥5s in the backend agent-call
    queue re-stamps `started_at` (the admission instant is kept in `queued_at`, the drained-backlog
    shape) and renews the capacity-slot lease at grant — and the refresher renews the slot every
    tick while parked — so a park never spends the run's own budget through the registry-blind
    stale sweep, the slot TTL, canary E-01 or `duration_ms`
  - A parked execution is **cancellable** (#2433): `terminate` flags the owning dispatcher (this
    worker, or via `execution:cancel:{execution_id}` the other) so the grant refuses to POST, and
    finalizes CANCELLED with the #679 shape; a cancel requested while the agent still had the run
    pending is consumed at spawn (`register()` kills the group and keeps the cancel marker)
  - The orphan error string states what was **observed** (#2433): which agent-side sets were checked
    (`not pending` only when the image reports `pending_ids`) and that no live dispatcher owned the
    row — never "completed on agent" for a row the agent never received
  - Auto-terminate: Executions confirmed running on agent but exceeding `timeout_seconds` are terminated via agent API
  - Race-condition guard: Conditional DB update (`WHERE status='running'`) prevents overwriting normal completions
  - Capacity/queue release: Slots and queue state released on recovery; atomic Lua-script queue release prevents TOCTOU
  - WebSocket broadcast: Frontend notified of watchdog recovery actions
  - Dispatch grace period: 60s grace for newly created executions before orphan detection
  - Systemic failure detection: Warns if >50% of recovery attempts fail in a single cycle
  - **Passive stale cleanup**: Marks stale executions (`status='running'` > 120 min) as `failed`
  - Marks stale activities (`activity_state='started'` > 120 min) as `failed` — a **backstop for
    the unclaimed only** (#1804): every writer that wins a terminal CAS now closes the paired
    dispatch activity itself (§10.15 in `scheduling.md`), so a row reaching this sweep means a
    producer is unowned. Runs **after** `_sweep_stale_slots` in the cycle (it used to run one line
    before the stale-slot reaper, so within a single cycle the 120-minute duration fabricator could
    beat a legitimate closer).
  - Recovery paths (watchdog `_recover_execution`, startup recovery, the two bulk sweeps via
    `_close_bulk_swept_activities`, the lease reaper, both backend-shutdown `CancelledError`
    handlers) close their execution's activity on the CAS-won branch — counted in
    `CleanupReport.activities_closed_on_recovery` (#1804)
  - Cleans up stale Redis slots (entries older than TTL)
  - One-shot startup sweep on backend restart
  - Periodic cleanup every 5 minutes
  - Admin-only status endpoint: `GET /api/monitoring/cleanup-status`
  - Admin-only trigger endpoint: `POST /api/monitoring/cleanup-trigger`
- **Constants**: Interval 300s, execution timeout 120min, activity timeout 120min, watchdog HTTP timeout 5s, dispatch grace 60s; in-flight marker TTL 60s / tick 15s / re-stamp threshold 5s (#2433)

### 12.10 Execution & Health-Check Retention (Issue #772)
- **Status**: ✅ Implemented (2026-05-11, Issue #772)
- **Requirement ID**: RETENTION-001
- **GitHub Issue**: #772
- **Description**: Bounded growth for `schedule_executions` (driven by per-run JSONL transcripts in `execution_log`, ~150–190 KB/row) and `agent_health_checks` so active fleets don't hit disk pressure within weeks. Production observation pre-fix: ~3.3 GB / ~9k rows on `schedule_executions` and ~200 MB / ~750k rows on `agent_health_checks`.
- **Key Features**:
  - **Two-stage retention on `schedule_executions`**: nulling `execution_log` past `execution_log_retention_days` preserves row + metadata (agent, status, cost, duration) for audit; full row DELETE past `execution_row_retention_days` for deeper retention.
  - **Per-cycle row budget**: each sweep caps at 5000 rows per 5-min cleanup tick so the first post-deploy backfill spans hours rather than holding a multi-minute write lock.
  - **Chunked SQL**: prune methods iterate `SELECT id ... LIMIT N` → `DELETE/UPDATE id IN (...)`, committing per chunk (avoids `SQLITE_ENABLE_UPDATE_DELETE_LIMIT` dependency).
  - **`iso_cutoff()` cutoffs**: time-window comparisons against ISO-Z TEXT columns use the helper from `utils/helpers.py`, per Architectural Invariant #16.
  - **Partial index** `idx_executions_completed_terminal ON schedule_executions(completed_at) WHERE status IN ('completed','failed','terminated')` drives both sweeps via index range scan.
  - **WAL checkpoint** after each cycle that reclaims rows (`PRAGMA wal_checkpoint(TRUNCATE)`).
  - **Daily VACUUM** via `db_vacuum_service.py` (APScheduler, 04:30 UTC, autocommit connection) for last-mile page reclaim.
  - **Admin-configurable** via `GET/PUT /api/settings/ops/config` using new ops keys: `execution_log_retention_days` (default 30), `execution_row_retention_days` (default 90), `health_check_retention_days` (default 7). `0` disables that sweep.
  - **Backward-compatible**: existing `cleanup_old_records()` (agent_health_checks) is reused with added `chunk_size` parameter; previously orphaned (not invoked from any tick), now wired into the cleanup service.
- **Constants**: Cleanup tick 300s, per-cycle row budget 5000, vacuum cron 04:30 UTC.

### 12.11 Terminal `backlog_metadata` PII Scrub (Issue #1449)
- **Status**: ✅ Implemented (2026-07-17, Issue #1449)
- **Requirement ID**: RETENTION-002
- **GitHub Issue**: #1449
- **Description**: `services/backlog_service.py::enqueue` `json.dumps`es the full drain-replay request — including `user_message`, `user_email`, and `system_prompt` — into `schedule_executions.backlog_metadata` so a queued task can be reconstructed at drain. That blob is read **only while `status='queued'`** (the backlog drain claims only queued rows; the #1083/#1081 result callbacks read the POST payload, not the row's metadata; canary E-04/G-04 are queued-scoped). On a **terminal** row it is stale PII sitting in the DB indefinitely, bounded only by the 90-day `execution_row_retention_days` DELETE. The scrub NULLs it as soon as the row reaches an authoritative terminal.
- **Key Features**:
  - **`db.scrub_terminal_backlog_metadata(chunk_size)`** — chunked `SELECT id ... LIMIT N` → `UPDATE ... SET backlog_metadata=NULL WHERE id IN (...)`, each chunk its own transaction (short write lock), mirroring `prune_execution_logs`.
  - **Authoritative terminals only** — `status IN ('success','cancelled','skipped')` (the `_AUTHORITATIVE_TERMINALS` set). **FAILED is deliberately EXCLUDED**: a FAILED row is resurrectable to SUCCESS via a late token-gated CAS (`park_expired_lease` keeps its `claim_token`), so its drain-replay intent must survive; FAILED PII stays bounded by the 90-day `prune_execution_rows`.
  - **Not age-gated, not operator-configurable** — the scrub is a **security invariant**, not a retention window. It runs unconditionally every cleanup tick (even when every #772 window is `0`) and has **no ops-settings key** — a fixed default sidesteps the #1638 floor-by-seed trap.
  - **Count-only logging** — the scrubbed count feeds the sweep report + the `_maybe_wal_checkpoint` sum (a scrub-only cycle still truncates the WAL); the `backlog_metadata` blob itself is **never** logged (it carries PII).
- **Location**: `services/cleanup_service.py::_sweep_retention_772` (sub-sweep), `db/schedules.py::scrub_terminal_backlog_metadata`.
- **No schema change, no migration, no new service.**
- **Deferred sibling (not in this change)**: callback/pull-path chat-session persistence (the other #1444 carve-out) is deferred to the pull single-applier work (#1081) — it must land WITH the FAILED-exclusion already shipped here.

---

### 12.12 Retention Windows Seeded on Every Install (Issue #2085)
- **Status**: ✅ Implemented (2026-08-28, Issue #2085)
- **Requirement ID**: RETENTION-003
- **GitHub Issue**: #2085 (completes the half of #1638 that #1645 left undone)
- **Description**: #1645 closed #1638 by reverting `OPS_SETTINGS_DEFAULTS` to the wide historical values and applying the #1039 community floor through explicit `system_settings` rows seeded on **fresh installs only**. Every install that has ever *upgraded* rather than been created fresh therefore had **no rows at all**, so `cleanup_service` resolved each of the 11 windows at prune time from a dict that ships inside the backend image and is replaced on every rebuild. The only thing between a future edit to that dict and the #1638 failure mode — a silent hard-DELETE of existing data seconds after the next boot, green `/health`, no error — was a code comment. This seeds an explicit row for every window that has none, at **the value already in force**, so no install resolves a retention window from the image again.
- **Key Features**:
  - **`database._seed_retention_windows{,_engine}`** — one writer per backend, called from `init_database()` on **every** boot regardless of install age (unlike the #1638 seed, which is fresh-install-only). Both arms `INSERT OR IGNORE` / `on_conflict_do_nothing`.
  - **Behaviourally inert** — it writes the number the prune already used, so nothing prunes differently the day it runs. That is what makes it shippable with no migration note and no operator action.
  - **Key set derived from `RETENTION_OPS_KEYS`**, never a second hand-written list, so a window added later is covered the day it ships rather than quietly inheriting the image default forever (ent#433 added two, #2216 a third — the issue text's "eight windows" was already stale at 11 when this landed).
  - **Ordering is load-bearing** — MUST run **after** `_seed_fresh_install_retention`. Both writers are insert-or-ignore, so the first to reach a key wins: reversed, a fresh install would silently receive the wide defaults (30/90/7/30) instead of the #1039 floor, deleting the community floor via the change meant to protect retention. Pinned behaviourally **and** by a source-order guard on both the SQLite and engine arms.
  - **Never clobbers an operator value; idempotent** under the racing workers both migration locks permit (they fail open).
  - **Fail-safe, never raises** — `init_database()` runs at import, so raising is a permanent boot crash-loop rather than a failed request. A skip leaves the install exactly where it is today, resolving from the wide code defaults.
  - **`backup_retention_days` included** — it is a retention window with the same image-default exposure. Seeding makes `OPS_SETTINGS_DEFAULTS`' value the one that lands in the DB for a key whose private reader (`db_backup_service.effective_backup_retention_days`, inverted coercion) falls back to its **own** module constant; the two are now parity-tested.
- **Stated tradeoff**: a seeded install stops inheriting later changes to the code default in **either** direction, so *widening* a window for existing installs becomes a deliberate migration rather than something that arrives silently with an image. That is the intended consequence — retention becomes explicit per-install config instead of implicit inheritance from whatever image happens to be running, symmetric with the rule the `OPS_SETTINGS_DEFAULTS` comment already imposes on narrowing.
- **Known adjacent gap (not fixed here)**: generic `DELETE /api/settings/{key}` carries no `RETENTION_OPS_KEYS` guard (only `PUT` does), so an admin can still delete a window row. After #2085 that is transient — the next boot re-seeds it — but the asymmetry with `PUT` remains.
- **Fleet impact**: ops#300 (the `/update` step 8e `CONST_RISK` false positive) is blocked on this shipping and reaching instances; once every install carries rows, step 8e can drop its source-text guessing for a plain assertion over the instance's own stored values.

## 30. CLI Tool (CLI-001)

### 30.1 CLI Package
- **Status**: 🚧 In Progress
- **Description**: Python Click CLI (`trinity`) that provides shell-level access to the platform
- **Key Features**: `pip install -e src/cli/`, mirrors core MCP tools as shell commands, JSON and table output
- **Location**: `src/cli/`

### 30.2 CLI Authentication (CLI-002)
- **Status**: ✅ Implemented
- **Description**: Email-based login flow for CLI users
- **Key Features**: `trinity init` (onboarding), `trinity login` (email + code), `trinity logout`, `trinity status`, config stored in `~/.trinity/config.json`
- **API**: `POST /api/access/request` (auto-approve whitelist), reuses `/api/auth/email/request` + `/api/auth/email/verify`

### 30.3 CLI Agent Operations (CLI-003)
- **Status**: ✅ Implemented
- **Description**: Core agent management commands
- **Key Features**: `trinity agents list|get|create|delete|start|stop|rename`, `trinity chat`, `trinity logs`, `trinity health`, `trinity skills`, `trinity schedules`, `trinity tags`

### 30.4 CLI Output Formatting (CLI-004)
- **Status**: ✅ Implemented
- **Description**: `--format json` (default, for scripting) and `--format table` (human-readable via Rich)

### 30.5 CLI Multi-Instance Profiles (CLI-005)
- **Status**: 🚧 In Progress
- **Description**: Named profiles for managing multiple Trinity instances (local, staging, production) from a single CLI installation
- **Key Features**: `trinity profile list|use|remove`, `--profile` global flag, `TRINITY_PROFILE` env var, legacy flat config auto-migration to `default` profile
- **Location**: `src/cli/trinity_cli/config.py`, `src/cli/trinity_cli/commands/profiles.py`

### 30.6 CLI Deploy Command (CLI-006)
- **Status**: ✅ Implemented
- **Description**: Deploy local agent directories to Trinity with `trinity deploy .`
- **Key Features**: Tar+base64 archive, POST to `/api/agents/deploy-local`, `.trinity-remote.yaml` tracking for idempotent redeploys, `--name` override, `--repo` for GitHub-based deploy, `.gitignore`-aware archiving, instance mismatch warning on redeploy
- **Location**: `src/cli/trinity_cli/commands/deploy.py`
- **Tracking file**: `.trinity-remote.yaml` (auto-added to `.gitignore`)

### 30.7 CLI MCP Key Auto-Provisioning (CLI-007)
- **Status**: ✅ Implemented
- **Description**: After `trinity init` or `trinity login`, automatically provision an MCP API key and store it in the profile
- **Key Features**: Calls `POST /api/mcp/keys/ensure-default`, stores `mcp_api_key` in profile, `trinity init` also writes `.mcp.json` with Trinity MCP server config
- **Location**: `src/cli/trinity_cli/commands/auth.py`

### 30.8 Agent Quota Enforcement (QUOTA-001)
- **Status**: ✅ Implemented
- **Description**: Per-role agent creation limits with admin exemption. Configurable per role via Settings UI.
- **Key Features**: Admin users exempt (unlimited), per-role defaults (creator=10, operator=3, user=1), configurable via `GET/PUT /api/settings/agent-quotas`, legacy `max_agents_per_user` fallback, system agents excluded from count, redeploys bypass quota, 429 response includes current/limit counts
- **Location**: `src/backend/services/settings_service.py` (`get_agent_quota_for_role`), `src/backend/services/agent_service/crud.py`, `src/backend/services/agent_service/deploy.py`, `src/backend/routers/settings.py`, `src/frontend/src/views/Settings.vue`

---

## 31. Canary Invariant Harness (CANARY-001)

### 31.1 Continuous Orchestration-Invariant Watcher (CANARY-001 — Phase 1)
- **Implements**: Issue #411 — first three invariants (S-01, E-02, L-03)
- **Description**: Background watcher service that runs deterministic
  orchestration-invariant checks against live platform state every 5
  minutes. Persists violations to a queryable table and classifies
  green→red transitions for an external alert sink. Catches the bug
  class behind PRs #378, #403, #129, #226 — race conditions and
  cross-component state drift that unit tests miss.
- **Architecture**: deterministic Python library (`src/backend/canary/`)
  shared between the watcher service (`services/canary_service.py`) and
  the on-demand admin endpoint (`POST /api/canary/run-cycle`). Library
  reads state but writes nothing; service writes violations and
  classifies transitions.
- **Phase 1 invariants**:
  - **S-01** Slot–row bijection (Redis ZRANGE vs SQL running rows, drain
    sentinels filtered)
  - **E-02** No phantom reversal (terminal executions stay terminal,
    detected via Redis-backed state comparison)
  - **L-03** Delete cascades (no orphan rows referencing removed agents
    in any cross-cutting table; no orphan Redis slot keys)
- **Storage**: `canary_violations` table; observed_state JSON column.
- **Activation**: gated by `CANARY_ENABLED=1` env var; disabled by
  default. Production deployment is staging/dev — the harness watches
  there, not in user-facing prod. `CANARY_ENABLED` and
  `CANARY_SLACK_WEBHOOK_URL` must be forwarded under `backend.environment:`
  in **both** `docker-compose.yml` and `docker-compose.prod.yml` (#1881
  part 1, shipped as #1876): prod compose launches standalone — no base-compose merge and no
  `env_file:` — so the explicit `environment:` list is the only path into
  the container, and the vars were wired into the dev file only. Staging/dev
  runs prod compose, so the harness was un-enableable on exactly the
  deployment it exists for: a documented `.env` lever that silently did
  nothing (#1039/#1056 packaging-gap class), and a silent-green one level
  above H-01 that no invariant can catch, since invariants only run inside
  the thing that isn't running. Pinned by
  `tests/unit/test_canary_env_prod_parity.py`.
- **Single-cycling-worker lease** (#1881 part 2): the FastAPI lifespan
  starts `canary_service` in **every** uvicorn worker (prod runs
  `--workers 2`) and the service held only a per-process `asyncio.Lock`,
  which guards re-entrancy inside one process and says nothing about
  cross-worker exclusion. Enabling the harness therefore meant two full
  cycles per interval — R-01 `docker exec`ing into every running agent
  container twice per 5 min, violations double-persisted (11,942
  `canary_violations` rows in 24h, measured on eu2), and two independent
  writers on every shared marker (`canary:last_cycle_at`,
  `canary:last_cycle_red`, `canary:e02:terminal_seen`,
  `canary:h01:suspect_since`). The two defects had to ship together: the
  compose fix alone converts a dormant bug into a live one. The scheduled
  loop now runs only when it holds the Redis `canary:leader` lease — SET
  NX, TTL `max(3×interval, 900s)`, own-lease-only refresh, best-effort
  release on `stop()` — mirroring `monitoring:leader` (#1464) and
  `opqueue:leader` (#1632). Every worker still runs its loop and re-checks
  each cycle, so leadership fails over when the holder dies with no
  restart; non-leaders log on the **transition** only, never per cycle.
  - **TTL floor**, the one deviation from `interval × 3`: a canary cycle's
    cost is dominated by R-01's `container.exec_run` sweep, which is bounded
    by no timeout and scales with *fleet size*, not with how often we look.
    A shortened interval must not shorten the lease below one sweep, or it
    lapses mid-cycle and leadership flaps — restoring the concurrent
    probing the lease exists to remove. The floor is a no-op at the default
    300s interval.
  - **Fail-open to leader** when Redis is unreachable. The precedents' own
    justification does not transfer — a duplicate canary cycle is *not*
    inert (it re-runs the sweep and double-persists rows) — so it is taken
    on different grounds: this is the one subsystem whose purpose is
    noticing that something went quiet, and a canary that stops is the
    silent-green failure H-01 exists to catch, one level up where nothing
    can see it. Duplicated probes are noisy and visible; silence is not.
    A Redis outage is also already a degraded state the harness announces
    (`sources_unavailable`; H-01 fires unconfirmed on an unreadable
    marker), and failing closed would suppress precisely those paths.
  - Consequently the lease is **best-effort, not mutual exclusion**:
    H-01's `CONFIRMATION_MIN_SECONDS` and R-01's `DWELL_SECONDS`
    elapsed-wall-clock gates stay load-bearing and must not be relaxed to
    "seen in a second cycle" on the strength of it. Both also ride out a
    real-time transient, which is a single-worker property.
  - Knock-on: a leader failover leaves up to ~1200s (TTL + interval) with
    nobody cycling, which exceeds R-01's `_MAX_OBSERVATION_GAP_SECONDS`
    (600) and restarts its dwell. Correct — a crashed leader is a genuine
    observation outage, and restarting is the fail-safe direction.
  - `run_cycle()` is deliberately **not** gated: `POST /api/canary/run-cycle`
    lands on an arbitrary worker, so gating it would make an explicit admin
    request return an empty payload roughly half the time under
    `--workers 2` — structurally identical to a green cycle, the exact
    ambiguity the 409 `"cycle in progress"` contract exists to remove.
  - Guard: `tests/unit/test_1881_canary_leader_lease.py`.
- **Fleet**: `config/canary-fleet.yaml` deploys two synthetic agents
  (`canary-fleet-burst` minute-cron, `canary-fleet-long` 5-min cron) via
  the existing `/api/systems/deploy` endpoint. Without the fleet, the
  watcher reports trivially-green cycles with no signal.
- **Alert sink**: Slack via incoming webhook URL configured by the
  `CANARY_SLACK_WEBHOOK_URL` env var (admin-side, no Settings UI — the
  audience is operators with shell access on staging/dev). Each
  green→red transition fires exactly one webhook POST with a Block Kit
  payload (severity emoji header, rendered violation summary, context
  line with snapshot_time + violation count + "last red Xm ago"
  badge). Unset = silent sink: cycles still run, violations still
  persist to `canary_violations`, only the outbound POST is skipped.
  Continuing-red invariants don't re-post — **except to complete an
  alert that was never delivered** (#1897). The dashboard-notifications
  path (writing `agent_notifications` rows via `db.create_notification`)
  was rejected on the product call.
  **Delivery is an outcome, not an assumption (#1897).**
  `emit_transition` reports `DELIVERED` / `SKIPPED` (no webhook
  configured — deliberately *not* a failure, or every default install
  would arm a retry per transition) / `FAILED`, and only a non-FAILED
  outcome counts the transition in `cumulative_transitions` or lists it
  under `transitions` in the run-cycle response; the undelivered set is
  surfaced beside it as `undelivered_invariant_ids`, so a webhook outage
  cannot make an admin `POST /api/canary/run-cycle` look like a green
  cycle. An undelivered transition is **re-attempted on a later cycle
  while the invariant is still red**, at most once per cycle interval
  (a floor, because `run_cycle()` is deliberately not leader-gated and
  manual polling would otherwise spend the whole window in seconds), for
  up to `MAX_ALERT_PENDING_AGE_SECONDS` (1800s, a module constant per
  the #1644 `MAX_ROWS_PER_SWEEP` precedent) per *contiguous failure run*
  — failures separated by more than 3× the interval start a fresh run,
  so brief flaps cannot consume the window a later long outage needs.
  Past the window a distinct ERROR names the invariant, the elapsed
  seconds and the last webhook error, and `cumulative_alerts_dropped`
  increments; `cumulative_transitions_detected` keeps counting flips so
  no single counter has to mean both "detected" and "delivered".
  **The exact bound, because "up to 1800s" reads tighter than it is:**
  the budget is evaluated AFTER each attempt (so the ERROR quotes the
  elapsed and error of the attempt that actually just failed, not a
  stale one), which means a run ends on the first attempt whose age
  *exceeds* the window rather than the last one inside it — at the
  5-minute default, **8 POSTs spanning 2100s (35 min)** per run, then
  silence. The **dual of the run-decay**, stated so it is not
  rediscovered as a bug: an invariant flapping red→green→red on a
  period longer than 3× the interval never accumulates run age and so
  never reaches a give-up — but it also never *retries* (it is green
  again before the floor opens), so it costs exactly one POST per red
  episode, which is the detection rate and is precisely the pre-#1897
  behaviour. A delivery-layer budget deliberately does not bound its
  own detector.
  The retried payload is always rebuilt from the CURRENT cycle's
  violations, and a pending entry only acts on a cycle where its
  invariant is red, so a retry is never stale content and never fires
  for something that went green. Retry state is **per-invariant**, in
  the Redis hash `canary:alert_pending` (field = invariant id),
  deliberately independent of the cycle-global `canary:last_cycle_at`
  cursor: withholding that cursor retries nothing (the invariant's own
  freshly-inserted row already post-dates it) and silently swallows an
  unrelated red→green→red flip instead. The entry is armed BEFORE the
  POST and `HDEL`'d on success, not armed on failure, because
  `asyncio.CancelledError` is not an `Exception` and `stop()` cancels a
  live cycle — a SIGTERM landing inside the webhook await would
  otherwise lose the alert on every deploy that coincides with a red
  cycle. Everything fails open: an unreadable or unwritable pending
  store degrades to exactly the pre-#1897 behaviour, never worse, and
  the *evidence* is never at risk because it lives in
  `canary_violations` (SQL) rather than in Redis. The alternative of an
  `alert_state` column on `canary_violations` — delivery state in the
  same failure domain as the evidence, queryable via
  `GET /api/canary/violations` — was rejected on scope (a dual-track
  SQLite + Alembic migration for a delivery bug), not on merit. Two
  workers can both retry one pending entry, which costs at most one
  duplicate message; #1881's posture on this same subsystem ("choose the
  duplicate over the silence") decides it. Guard:
  `tests/unit/test_1897_canary_alert_delivery.py` — under `tests/unit/`
  because no CI workflow runs the canary suite itself (#2037).
- **Instance attribution (#1987)**: the payload names the instance that
  fired it — a `[eu2]` prefix on both the Block Kit header and the `text`
  fallback — so instances sharing one webhook (as `dev` and `eu2` do since
  the #1766 soak) stay tellable apart. A webhook carries no sender
  identity, and continuing-red gating makes each alert a one-shot, so
  anything the message omits is not recoverable from a later one.
  `services/instance_identity.py::get_instance_label()` resolves it:
  optional `TRINITY_INSTANCE_NAME` override → first DNS label of
  `FRONTEND_URL`'s host (`https://eu2.abilityai.dev` → `eu2`; an IP
  literal keeps its whole host) → `installation_id[:8]` → unlabelled.
  Deliberately no new *required* var: managed instances already carry
  `FRONTEND_URL`, so attribution improves fleet-wide without an `.env`
  rollout. Every tier degrades instead of raising — an unlabelled alert
  is the prior behaviour, a lost alert is the failure the sink exists to
  prevent. The label is sanitized (ASCII-alnum + hostname punctuation,
  32-char cap) at resolution *and* at the render boundary, so it can
  neither forge Slack markup (`<!channel>`) nor overflow the 150-char
  header cap Slack rejects the whole message on.
- **Determinism**: invariant checks are pure functions
  `check(snapshot) → list[ViolationReport]`. Same snapshot input always
  yields the same output. No LLM reasoning anywhere in the canary path.
- **Phase 2 / 3 (shipped, #882)**: S-02, E-01, E-05, B-01 (Phase 2) and
  S-03, B-02, R-01 (Phase 3). E-06 shipped separately (#1472).
- **Phase 4 (shipped, #1077)**: four pure single-table predicates over
  `schedule_executions`, no new source types. E-03 (completed rows populated —
  `completed_at IS NOT NULL`, `completed_at`-only predicate) and G-03 (clock
  sanity — `started_at ≤ completed_at`, ~1s tolerance, UTC-aware parse) ride a
  shared terminal-row collector (`_collect_terminal_rows`, windowed on
  `started_at`, `LIMIT 5000`). E-04 (queued-row metadata integrity —
  `queued_at NOT NULL` AND `backlog_metadata` non-NULL + JSON-parseable) and
  G-04 (no raw credentials in `backlog_metadata` — secret-prefix regex scan)
  ride the queued-row metadata `_collect_executions` captures, scoped strictly
  to `status='queued'` rows (so #1449's deferred terminal-row NULL-out can't
  false-fire). E-04/G-04 are stacked on #1450's queued-read rework and land
  after it. **Credential safety:** E-04/G-04 violations persist to
  `canary_violations`, so neither ever echoes the raw `backlog_metadata` — E-04
  reports the failed-predicate reason code, G-04 the matched pattern name only.
- **Phase 5 (shipped, #1813)**: **H-01 collector blindness** — the harness's
  first *self*-check, and the reason the `H-` (harness health) id family exists:
  every other invariant means "the system is broken", H-01 means "the observer
  is blind", and an H-01 violation invalidates every other green in that cycle.
  #1540 repointed the SQL-tier collectors onto the configured engine but left
  the failure *shape* untouched — a collector reading an empty or unreachable
  source returns zero rows, which is indistinguishable from a genuinely clean
  fleet, so both report green. H-01 fires when the roster read
  (`_collect_known_agents`) returns zero rows or raises **while an independent,
  non-SQL source proves the fleet is alive**: Docker container presence
  (`docker_agent_names`, read from the container list *before* any `exec_run`,
  since `zombie_counts` is keyed by exec success and thins on a degraded
  container) ∪ Redis slot keys (`orphan_redis_slots`, corroborating only — slot
  keys exist solely while an execution holds a slot). Docker is collected
  **before** the roster read, so it still supplies evidence on the arm where
  that read raises and the collector returns early; Redis needs `known_agents`
  and cannot. Reason codes
  (stable — trinity-enterprise#202 scores on them): `roster_read_failed` /
  `roster_empty_contradicted` (critical) / `roster_empty_unverifiable` (major —
  the evidence source was unreachable, was never read, or **only Redis** had
  anything to say: `orphan_redis_slots` is by definition slot keys whose agent
  is absent from `agent_ownership`, i.e. L-03's leaked-slot state, so treating
  it as a contradiction would page critical over a correct roster plus an
  unrelated leak). `docker_available`/`redis_available` are **tri-state**
  (`None` = the collector never ran) because `sources_unavailable` cannot
  express a skipped collector. **Confirmation on elapsed
  wall-clock** (`CONFIRMATION_MIN_SECONDS`, marker `canary:h01:suspect_since`,
  E-02's cross-cycle-state precedent) so the last-agent delete race — DB row
  gone, container still tearing down — cannot false-fire. Deliberately NOT "a
  second cycle": prod runs `--workers 2` and, when the gate was written,
  `canary_service` held no leader lease, so both loops shared the marker and
  worker B would confirm worker A's sighting seconds later, collapsing the
  gate. The #1881 `canary:leader` lease does not retire the rule — it fails
  open to leader on a Redis outage, restoring concurrent loops over the shared
  marker, and the transient being ridden out is real-time regardless of worker
  count. An unreadable *or unwritable*
  marker fires *unconfirmed* rather than skipping,
  because a guard that cannot self-check must say so; the marker carries a 24h
  TTL refreshed every suspicious cycle, so a `_clear_marker` that silently
  failed cannot leave the gate armed forever. The gate applies to **every**
  arm including `roster_read_failed` — a raised roster read is often a
  momentary DB blip, and paging critical on one is how a safety net gets muted.
  A whole-database outage now reaches the check at all: `_run_cycle_inner`'s
  pre-cycle latest-violation read is fail-open (it previously raised before
  `collect_snapshot` ran, so H-01 never executed), with transition detection
  falling back to `canary:last_cycle_red` so a persistent outage chirps once
  rather than every cycle. Scoped to the roster read
  ONLY: on a live-but-quiet fleet `terminal_rows`/`enabled_schedules`/
  `orphan_refs`/`terminal_exec_statuses` are all legitimately empty, so a
  general "any SQL collector reads zero" rule would false-alarm on every idle
  install. Dual-track by construction (a pure function over the `Snapshot`; it
  issues no SQL). **Residual:** an entirely *stopped* fleet has no containers
  and no slots, so no evidence exists and H-01 can only reach
  `roster_empty_unverifiable`; partial blindness (roster returns 1 of 20) is out
  of scope, since a count comparison would false-fire on create/stop races.
- **Registration**: each new invariant is a new file under
  `src/backend/canary/invariants/` + a registry entry (per the catalog at
  `docs/testing/orchestration-invariant-catalog.md`); the service and API
  surface stay unchanged. **It must also carry all four per-invariant alert
  surfaces in `services/canary_alerts.py`** — `_INVARIANT_NAMES`,
  `_INVARIANT_RUNBOOKS`, and an id branch in each of `_render_message` and
  `_render_forensic` — or its green→red Slack alert degrades to a bare-id
  fallback with no name, evidence, or next step (#1880). Enforced by
  `tests/unit/test_1880_canary_alert_parity.py`, bidirectionally (a stale or
  typo'd id fails too). Source the name from the invariant module's own
  docstring title, **not** the catalog: a catalog title can over-claim what
  shipped (G-03/G-04 carry an "implemented predicate deviates" note), so a
  catalog-sourced name can confidently mislabel a live alert. The ids
  themselves agree since #2337: the catalog's `E-06` had named the
  unimplemented #129 orphan check while the registry's `E-06` was "no overdue
  `next_run_at`" — the #129 entry was re-homed to `E-09` (operator ruling,
  2026-09-12), the catalog's *Canary mapping* table joins every registry
  module to its catalog entry, and `tests/unit/test_2337_invariant_namespace.py`
  fails on any row where the two ids differ. Journey records
  (`tests/journeys/catalog.yaml`) resolve their `invariants:` against the
  catalog's `**X-NN**` definitions through the same parser
  (`tests/unit/_invariant_catalog.py`), never against a summary table.
- **Testing method — one document (Rail R5, #2339)**: the method these guards
  serve — promises (journeys) and invariants (this catalog) asserted against a
  live stack, the CI lanes as built, and the acceptance bar for a harness — is
  written once in `docs/testing/STRATEGY.md`. `docs/testing/` is held to that
  file plus the catalog and the generated `JOURNEYS.md`, with `phases/` (the
  click-through scenarios `/ui-sweep` runs) and `ui-sweep/` (its dated reports)
  as the only subdirectories, by `tests/unit/test_2339_testing_docs_consolidated.py`,
  which also pins STRATEGY's tier and workflow claims to `tests/run-full.sh` and
  `.github/workflows/`. Retired material is archived under `docs/archive/testing/`
  and indexed in `docs/archive/README.md`; nothing is deleted.

### 31.2 Canary Run-State Observability (#2217)
- **Status**: ✅ Implemented (2026-08-16)
- **GitHub Issue**: #2217
- **Problem**: nothing reported whether the harness is running. A disabled
  canary emits zero violations — byte-for-byte identical to a clean fleet. This
  is the **H-01 class one level up, applied to the detector itself**: H-01
  catches a blind collector *while a cycle runs*; it structurally cannot catch
  "no cycle is running at all" (a dead loop emits nothing). The harness had been
  switched OFF on the dev instance on the belief its snapshot reader was
  SQLite-only and would go blind on PostgreSQL — a constraint **retired by #1540**
  (every SQL-tier collector now reads the configured backend through the
  `get_engine()`/`DATABASE_URL` seam; `src/backend/canary/` has zero `sqlite3`
  imports). Re-enabling is a pure ops toggle (`CANARY_ENABLED=1` in the instance
  `.env` + redeploy) — the compose wiring shipped in #1876; this requirement adds
  only the surface that makes the state observable.
- **Primary surface**: `GET /api/canary/status` (admin-only, `require_admin`) →
  `CanaryService.get_run_status()` (Invariant #1 — logic in the service, thin
  router). Response `CanaryStatusResponse` (`models.py`, Invariant #14):
  `enabled` (`CANARY_ENABLED` is `1`/`true`/`yes`/`on`, any case), `status`
  (`disabled|healthy|stale|unknown`), `last_cycle_at`,
  `seconds_since_last_cycle` (clamped `max(0, int(age))`), `interval_seconds`,
  `stale_after_seconds`, `alert_sink_configured`, `redis_available`.
- **The contract the surface answers**: it reports the **shared** Redis cursor
  `canary:last_cycle_at` — written at cycle END with `snapshot.snapshot_time`,
  the instant the leader's collection *started*. So it answers "the
  collection-start instant of the last cycle the leader completed", and **lags
  real completion by up to one cycle's duration**. It is NOT "is the loop alive"
  and NOT literally "when a cycle finished". The **shared** cursor is read (never
  the per-worker `self.last_run_at`/`cumulative_cycles`): with #1881's leader
  lease only one worker cycles, so a non-leader answering the request has
  stale/zero in-process counters.
- **`status` derivation** (AC#3 — three states all distinct from
  enabled+fresh+zero-violations):
  - `disabled` — `enabled=False`. Clean, **never** an alarm; Redis is never read
    (`redis_available=None`). Default-OFF is the normal state for most installs.
  - `unknown` — enabled but no readable timestamp (cursor never written yet **or**
    Redis raised **or** unparseable). **Fail-open**, never an alarm.
  - `stale` — enabled, cursor readable, `age > stale_after_seconds`. The incident
    case.
  - `healthy` — enabled, cursor readable, `age ≤ stale_after_seconds`.
- **Staleness threshold** `stale_after_seconds =
  _max_failover_seconds() + _MAX_CYCLE_LEASE_SECONDS` (≈780 + 900 = **1680s** at
  defaults), both terms the service's own constants so the threshold cannot drift
  out of step with the timing it guards. It is **provably above BOTH** the
  leader-failover window (~780s) AND a legitimately-slow-but-healthy cycle: a
  cycle may run up to `_MAX_CYCLE_LEASE_SECONDS` (900s, R-01's `docker exec`
  sweep wedge-yield ceiling) before it is deemed wedged, and because the cursor
  carries the collection-start instant, a healthy leader's observed cursor age
  reaches `interval + cycle_duration` (up to 1200s). Budgeting only
  `_max_failover + interval` (1080s) would false-`stale` a working harness.
- **`alert_sink_configured` is a deliberately separate field** (not folded into
  `status`): liveness and can-it-alert are orthogonal facts, and an
  enabled+cycling canary with no `CANARY_SLACK_WEBHOOK_URL` persists violations
  but **pushes nothing** — a silent-green canary that must not read as an
  unqualified `healthy`. Read on **every** path (including disabled — an operator
  wiring up a canary wants the sink state before flipping it on).
- **Secondary surface**: `canary_enabled` boolean on `GET /api/settings/feature-flags`
  (any authed user, public-safe), beside `mcp_agent_chat_pull_enabled` /
  `redelivery_governor_enabled` — the observability-only flag home. **Boolean
  only**; last-cycle/stale/sink detail stays admin-only on `/status`. Backed by a
  thin public `CanaryService.is_enabled()` wrapping `_is_enabled()` so "is the
  canary enabled" has one source of truth; the handler imports `canary_service`
  **function-locally** (a top-level import would pull the whole `canary` package
  into the settings-router load).
- **A manual `POST /api/canary/run-cycle` also advances the cursor**, so
  `/status` reports last-cycle across scheduled AND on-demand cycles — it is not a
  probe for scheduled-loop liveness specifically.
- **Backend-agnostic since #1540** — safe to keep `CANARY_ENABLED=1` on
  PostgreSQL. Stated in `docs/POSTGRESQL_SETUP.md` and
  `docs/migrations/SQLITE_TO_POSTGRES.md` (AC#4) so the next operator does not
  re-derive the retired SQLite-only constraint from the docs.
- **Deferred (follow-up)**: an **active push** liveness alarm. A pull-only
  `/status` is queryable-if-asked; the bug's narrative ("switched off during an
  incident, silently never switched back on") is a push problem. The canary
  cannot self-emit its own not-running (H-01 recursion), but a different
  always-on process (`cleanup_service` / `src/scheduler/`) could read
  `canary:last_cycle_at` + `_is_enabled()` and push via the existing Slack sink on
  `enabled && stale`. Deferred because it needs its own default-OFF gating so it
  never alarms an install that never opted in — the exact false-alarm risk the
  issue warns against.
- **Location**: `src/backend/services/canary_service.py`
  (`get_run_status`, `is_enabled`, `_read_last_cycle_for_status`),
  `src/backend/routers/canary.py` (`GET /status`),
  `src/backend/models.py` (`CanaryStatusResponse`),
  `src/backend/routers/settings.py` (`canary_enabled` flag).
- **Guard**: `tests/unit/test_2217_canary_status.py` (the `tests/test_canary_*.py`
  root suite runs in no CI workflow, #1880 — new guards go under `tests/unit/`).

---

## 35. Enterprise Edition Architecture (#847)

### 35.1 Open-Core Seam — Private Submodule Integration (#847)
- **Status**: ✅ Implemented (2026-05-21)
- **GitHub Issue**: #847 (design + paid-module catalog tracked privately in `trinity-enterprise`)
- **Description**: A generic extension seam in the public backend for loading
  closed-source modules from a private git submodule at
  `src/backend/enterprise/`. The seam is feature-agnostic — it carries **no
  enumeration of which capabilities are paid**; that catalog and the
  per-module designs live only in the private `trinity-enterprise` repo.
- **Key mechanism (public)**:
  - `EntitlementService` (`src/backend/services/entitlement_service.py`) — a
    registry. `register_module(feature_id)` populates a set; `is_entitled()` /
    `list_entitled_features()` read from it. OSS builds never call
    `register_module` → empty set → deny everything. `TRINITY_OSS_ONLY=1` is a
    hard override (denies even when modules ARE registered).
  - `requires_entitlement(feature_id)` (`src/backend/dependencies.py`) — a
    FastAPI dependency factory mirroring `require_role`; HTTP 403 when not
    entitled.
  - Conditional loader in `src/backend/main.py` —
    `try: from enterprise.backend import register_enterprise; register_enterprise(app) except ImportError: pass`.
    OSS-only builds (no submodule) silently no-op.
  - `/api/settings/feature-flags` exposes `enterprise_features: list[str]` —
    empty in OSS mode, populated when the private submodule is mounted; the OSS
    frontend reads it to decide which gated surfaces to render (same pattern as
    `session_tab_enabled` / `voice_available`).
  - Enterprise Vue components ship in the OSS bundle (no algorithmic IP — the
    moat is the private backend logic); they are gated purely by the
    server-driven `enterprise_features` list.
- **Tunables (env)**: `TRINITY_OSS_ONLY` (`0`/`1`, default `0`) — force
  OSS-only mode regardless of submodule presence.
- **Private (not in this repo)**: the specific module catalog, their routers and
  private schema, the licensing/entitlement enforcement design, and the
  commercial rationale are documented privately in `trinity-enterprise`.

### 35.2 Seam DX — Optional Submodules, Public Install Doc, Edition Surface (#1443)
- **Status**: ✅ Implemented (2026-07-04)
- **GitHub Issue**: #1443 (epic #1258)
- **Description**: Make the open-core seam discoverable and friction-free.
  Both private submodules (`.claude`, `src/backend/enterprise`) are marked
  `update = none` in `.gitmodules`, so a fresh public clone +
  `git submodule update --init --recursive` completes **without credentials**
  (git skips them, exit 0). Mounting is an explicit per-clone opt-in.
- **Opt-in mechanics** (empirically verified): under `update = none`, a plain
  `--init <path>` is *also* skipped, and a one-shot `--init --checkout` copies
  `none` into local config (future plain updates skip again). The durable
  opt-in is config-first: `git config submodule.<path>.update checkout`, then
  `git submodule update --init <path>`. Existing clones initialized while
  `.gitmodules` had `update = checkout` (i.e. `.claude` post-init) carry a
  protective local override; enterprise clones do NOT and need the one-time
  config line (documented in `docs/ENTERPRISE.md`; `deploy-dev.yml` sets it,
  judges init success by the populated marker file, since skip == exit 0,
  fetches the superproject with `--no-recurse-submodules` so a pointer bump
  cannot make the fetch dial the submodule's SSH URL before the PAT transport
  exists, and fails the run after the health check when the sync leaves a
  stale tree — #2578).
- **Public install doc**: `docs/ENTERPRISE.md` — generic seam only (mount
  commands, HTTPS-PAT URL override, rebuild, verification via boot line /
  feature-flags / `edition`); guard-compliant per
  `.github/workflows/enterprise-docs-guard.yml`.
- **Edition surface**: `GET /api/version` returns
  `edition: "oss" | "enterprise"` + `enterprise_features: list[str]`, both
  derived from `entitlement_service.list_entitled_features()` (the same
  source as feature-flags — surfaces can't diverge). Semantics: *effective*
  runtime entitlement, not submodule-on-disk; `TRINITY_OSS_ONLY=1` or a
  fully-failed registration → `"oss"`; partial registration → `"enterprise"`
  with the surviving modules listed. Handler imports the service
  function-locally (test-stub compatibility); `_build_version_payload` stays
  stdlib-pure with `edition`/`enterprise_features` threaded as parameters.

---

## 36. Build Info Surface (#926)

### 36.1 Version Chip + Git Commit Detail (#926)
- **Status**: 🚧 In Progress
- **Implements**: Issue #926
- **Description**: Operators need an in-app way to confirm which commit
  is actually deployed. Pre-#926, only the `VERSION` file (semver
  string) plus an optional `BUILD_DATE` env var were exposed via
  `GET /api/version`. Operators had to SSH or `docker inspect` to
  resolve "is my fix deployed?" — a recurring friction point during
  hotfixes and incident response. This surfaces git commit + branch
  metadata baked in at backend image build time.
- **Backend (`GET /api/version`)** — extended payload:
  ```json
  {
    "version": "0.9.0",
    "platform": "trinity",
    "edition": "oss",
    "enterprise_features": [],
    "components": { … },
    "runtimes": ["claude-code", "gemini-cli", "codex", "opencode"],
    "build_date": "2026-05-25T14:00:00Z",
    "git_commit": "f1ba610fab…full sha…",
    "git_commit_short": "f1ba610f",
    "git_commit_subject": "review(#929): drop dead accessor…",
    "git_commit_timestamp": "2026-05-25T11:45:00+00:00",
    "git_branch": "dev",
    "voice_enabled": false
  }
  ```
  All new fields default to `"unknown"` when the build args are
  absent (local dev / volume-mount workflows). Endpoint stays
  JWT-authenticated (SEC-180).
- **Build wiring**:
  - `docker/backend/Dockerfile` accepts `GIT_COMMIT`,
    `GIT_COMMIT_SUBJECT`, `GIT_COMMIT_TIMESTAMP`, `GIT_BRANCH`,
    `BUILD_DATE` as `ARG`s and re-exports each as `ENV` so the
    runtime reads them via `os.getenv()`.
  - `docker-compose.yml` `backend.build.args` block forwards the
    `${GIT_COMMIT}` etc. shell vars from the environment so
    `docker compose build` picks them up automatically.
  - `scripts/deploy/start.sh` exports the args from the local repo
    before the build: `git rev-parse HEAD`, `git rev-parse --abbrev-ref HEAD`,
    `git log -1 --pretty=%s`, `git log -1 --pretty=%cI`, and
    `date -u +%Y-%m-%dT%H:%M:%SZ`.
- **Frontend**:
  - `NavBar.vue` renders a small muted version chip (e.g. `v0.9.0`).
    Click opens a modal with the full build-info block.
  - `Settings.vue` adds a "Build Info" subsection showing version,
    commit short SHA + full SHA, commit subject + ISO timestamp,
    branch, build date.
  - One-shot fetch on app mount via a `useBuildInfo()` composable
    that caches the response — build metadata never changes at runtime.
- **Out of scope**: per-component version drift (frontend vs
  backend), MCP server version surface (the MCP TypeScript
  package has its own `package.json` version), agent base-image
  commit metadata. Follow-ups if useful.

---
