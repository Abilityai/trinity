# Upgrading Trinity

Apply a new Trinity release to a running instance. The procedure keeps agent containers running throughout — only the platform services are rebuilt (source installs) or re-pulled (hosted installs) and restarted.

## The one command

On the host, in the Trinity checkout:

```bash
./scripts/deploy/update.sh --check   # preflight only — changes nothing
./scripts/deploy/update.sh           # update to the newest release tag
./scripts/deploy/update.sh --to v1.0.0
```

A target older than your checkout is refused, because an install on a release candidate or a branch is often ahead of the newest release. Pass `--allow-downgrade` if you mean it.

### First update from a release without this command

Older checkouts do not contain `update.sh`. Run a copy from outside the checkout. Do not copy it into `scripts/deploy/`: the untracked file would block the checkout of the release that tracks it. Replace `<release>` with a release that contains `update.sh`:

```bash
git fetch --force --tags origin
mkdir -p /tmp/trinity-update
git show <release>:scripts/deploy/update.sh    > /tmp/trinity-update/update.sh
git show <release>:scripts/deploy/update-db.py > /tmp/trinity-update/update-db.py
bash /tmp/trinity-update/update.sh --dir "$PWD" --to <release>
```

After that the script is in the checkout. Rolling back to the older release removes it again, so the next update starts from this step.

(`trinity update` from the [CLI](../../../CLI.md) runs the same script.) It works out how the install was deployed — dev, source-built production (with or without the enterprise overlay) or hosted — from the running backend's own compose labels, so it never runs the wrong file set. Then it:

1. **Preflights** before touching anything: Docker reachable, `CREDENTIAL_ENCRYPTION_KEY` set, no local edits to tracked files, enough free disk, the compose files render, and on an enterprise install the enterprise pin recorded by the target release is available. Any failure stops here with nothing changed.
2. **Backs up the database** through the running backend (SQLite: a verified copy at `backups/pre-migration-<timestamp>.db`; PostgreSQL: a fresh `pg_dump` at `backups/pre-update-<timestamp>.dump`), and records the schema position — which migrations the database has applied.
3. **Checks out** the target, and on an enterprise install the enterprise tree at the pin that release records.
4. **Compares published ports** (address and port) with what is running. If a binding would move or disappear (for example because a `.env` key such as `FRONTEND_PORT` now applies), it puts the checkout back and stops before any container changes — pass `--accept-port-change` once your proxy is updated. A binding that is only added prints a warning and the update continues. An install still on v1.0.5 or earlier meets this once: those releases published the log collector's and the metrics collector's ports on the host and later ones publish none, so the update stops, lists each as `MOVED … -> [none]`, and asks for `--accept-port-change`. Nothing outside the stack should depend on those ports.
5. **Rebuilds and restarts** the platform services (hosted: pulls via `start.sh --hosted`). The agent base image is rebuilt only when the release changed it (`--rebuild-base` forces it); agents pick it up on their next cold stop/start.
6. **Verifies the published URL** — `FRONTEND_URL` from `.env`, or `--url https://your-domain` — not just `localhost`, retrying for up to two minutes while the frontend restarts (`TRINITY_UPDATE_PUBLISHED_TIMEOUT`): the page must be real HTML, its hashed UI bundle must load (on an install started with plain `start.sh`, the development server's entry module counts instead), and `/api/auth/mode` must answer through the same address. On an enterprise install it also confirms the enterprise modules registered.

If verification fails it prints `./scripts/deploy/update.sh --rollback` (and offers it on a terminal). Rollback first checks whether a migration ran during the update:

- **No migration ran** — the code, the enterprise tree and the hosted image tag return to the recorded version, are rebuilt and re-verified. The database is untouched. On a hosted install left on `latest`, the tag to return to is read from the running image; if it cannot be, the update warns and the rollback refuses, so pin `TRINITY_IMAGE_TAG` before updating.
- **A migration ran** (or it cannot tell) — it **refuses** to roll back the code alone, because the older release cannot be assumed to run on the newer schema. It names the pre-update backup and prints the exact steps: stop `backend` and `scheduler`, restore the backup (the commands are printed for SQLite or PostgreSQL), then run `./scripts/deploy/update.sh --rollback --db-restored`. Restoring discards every write made since the backup, so it never happens automatically.

Three things to know about a rollback:

- **On the bundled PostgreSQL, the printed restore command ends with one `pg_restore` error line about `transaction_timeout` and exit code 1.** The restore is complete; go on with `--rollback --db-restored`. This is a known issue.
- **A rollback recreates no agent.** An agent that was restarted after the update keeps the newer image until its next stop and start.
- **An update is carried out by the script of the version you are leaving**, so a fix to the update itself takes effect from the following update on. One case matters when updating to v1.1.0: on an install started with plain `./scripts/deploy/start.sh` (the development compose file), the update is applied and then ends with *The update did not verify* and advice to roll back, because the older script does not accept the development server's page. Do not roll back for that message alone when the line above it says the page `references no hashed /assets/ bundle`. Check the running backend instead: `docker exec trinity-backend printenv VERSION` starts with the new version after a good update.

`--verify` runs step 6 on its own at any time.

**After the update, stop and start every agent.** A release that changes the agent base image reaches a running agent only at its next cold stop and start; until then the agent runs on the old image (see [Base Image Upgrade](#base-image-upgrade-if-needed)).

The manual procedure below is what the command automates; use it when you need to run a step by hand.

## When to Run This

- **Source install** (`docker-compose.yml` or `docker-compose.prod.yml`): after every `git pull` that includes changes to platform code (backend, frontend, MCP server, scheduler). Skip it for documentation-only changes.
- **Hosted install** (`start.sh --hosted`, including the DigitalOcean 1-Click): whenever you move `TRINITY_IMAGE_TAG` to a new release. If you left the tag at `latest`, **every** re-run of `start.sh --hosted` is an upgrade — pin a version on any install you intend to keep.

---

## Pre-flight Checklist

Before touching anything:

- [ ] **Back up the database** (Step 1 below — do this first, always). The update command takes its own copy first (`pre-update-<timestamp>.dump` on PostgreSQL), and a SQLite install also gets a `pre-migration-<timestamp>.db` copy at boot whenever a schema migration is about to run, but an explicit copy you can name is still the one to roll back to.
- [ ] Confirm at least 5 GB disk free: `df -h /` (the update command refuses to start with less; `TRINITY_UPDATE_MIN_FREE_GB` changes the threshold)
- [ ] Note the current version: `git rev-parse HEAD` (source) or the `TRINITY_IMAGE_TAG` line in `.env` (hosted)
- [ ] Check that no critical agent tasks are running: `docker ps --filter "label=trinity.platform=agent"`
- [ ] Confirm Docker is running: `docker info >/dev/null 2>&1`
- [ ] Hosted: confirm the release is published — the `v0.9.1` / `0.9.1` / `0.9` tags appear on GHCR for every release tag (a pre-release tag such as `v0.9.5-rc1` publishes its own tags but never moves `latest`)

---

## Procedure

### Step 1: Back Up the Database

The database is the critical state. Back it up before every upgrade.

```bash
# Development (named volume)
docker run --rm \
  -v trinity_trinity-data:/data \
  -v ~/backups:/backup \
  alpine cp /data/trinity.db /backup/trinity-$(date +%Y%m%d-%H%M%S).db
```

> On a production or hosted server the database lives in a bind-mount directory (`TRINITY_DATA_PATH`, default `./trinity-data` in the checkout — e.g. `/srv/trinity-data/`, or `/opt/trinity/trinity-data/` on a DigitalOcean Droplet), not in the named volume. Adjust accordingly:
> ```bash
> cp /srv/trinity-data/trinity.db ~/backups/trinity-$(date +%Y%m%d-%H%M%S).db
> ```

A plain `cp` of a live database can be torn by a write in flight. For a guaranteed-consistent copy while the platform is running, use the online-backup form in [Backup and Restore → Manual On-Demand Backup](backup-and-restore.md#manual-on-demand-backup), or simply keep the newest automatic artifact from `backups/` in the data directory.

Verify the backup is readable:

```bash
sqlite3 ~/backups/trinity-<timestamp>.db ".tables"
# Expected: a list of table names, no errors
```

> **PostgreSQL deployments** (a `postgresql://` `DATABASE_URL` — every hosted install that started fresh on the bundled database): back up with `pg_dump` instead of copying `trinity.db`, for example `docker exec trinity-postgres pg_dump -U trinity -Fc trinity > ~/backups/trinity-pg-$(date +%Y%m%d-%H%M%S).dump` — see [Backup and Restore](backup-and-restore.md). PostgreSQL schema migrations run automatically on backend boot, same as SQLite.

### Step 2: Pull Latest Changes

**Source install:**

```bash
git pull origin main
```

Review what changed:

```bash
git log --oneline -10
git diff HEAD~1 HEAD --stat
```

If anything under `docker/base-image/` appears in the diff, see [Base Image Upgrade](#base-image-upgrade-if-needed) below.

**Hosted install:** pin the new release in `.env` (the last `TRINITY_IMAGE_TAG` line wins) and check out the matching tag, so the compose file and the mounted `config/` move with the images:

```bash
echo 'TRINITY_IMAGE_TAG=v0.9.1' >> .env
git fetch --tags && git checkout v0.9.1
```

`start.sh` reads the pin from `.env`; a value exported in the shell overrides it for that run only.

### Step 3: Rebuild Platform Services

When updating Trinity code, rebuild the platform images only:

```bash
docker compose build --no-cache backend frontend mcp-server scheduler
```

The `trinity-agent-base` image is **not** rebuilt by this command. Rebuilding it means every agent has to be restarted to adopt it, so it is a separate step: rebuild it when anything under `docker/base-image/` changed in the release, via `./scripts/deploy/build-base-image.sh`. See [Base Image Upgrade](#base-image-upgrade-if-needed).

For production:

```bash
docker compose -f docker-compose.prod.yml build --no-cache backend frontend mcp-server scheduler
```

#### Hosted (pull-only) installs

There is nothing to build. One command re-pulls the four platform images **and** the agent base image, retags the base image locally, and brings the stack up:

```bash
./scripts/deploy/start.sh --hosted
```

Do not substitute a bare `docker compose -f docker-compose.hosted.yml pull`: the agent base image is not a compose service, so that pull skips it and leaves every agent on the old runtime. `start.sh --hosted` also performs Step 4 for you — `docker compose up -d` recreates only the containers whose image changed and leaves the agent network in place — so continue at [Step 5](#step-5-verify).

**Caddy-fronted installs (DigitalOcean 1-Click, the installer script, AWS, Vultr).** On a host that `start.sh --provision` prepared (it finds `/etc/trinity/public-ip` and an installed `caddy` service), the same re-run also brings Caddy in line with the new release — no `--caddy-only` step:

- Before touching `.env` or the stack it takes the provisioning lock the IP-refresh timer uses, so a refresh cannot rewrite the Caddy configuration or recreate a service mid-upgrade. If the web UI's `FRONTEND_BIND_ADDRESS` is empty, it is set to `127.0.0.1` (only Caddy needs that port).
- Before pulling, it checks that the ingress network's range (`TRINITY_PROXY_PREFIX`, default `172.30.0.0/24`) is free and stops — changing nothing — if another Docker network already uses it, naming that network. Set a free `/24` prefix in `.env` and re-run.
- After the backend is healthy and the web UI answers on its local port, it re-renders the Caddyfile. Caddy is pointed at the web container's PROXY-protocol listener (`127.0.0.1:${CADDY_PROXY_PORT:-18082}`) only after a live check that the listener answers. A recreated web container answers on its ordinary port before this listener is ready, so the run waits up to 90 seconds for it. That listener is what carries each visitor's address to Trinity, so per-client sign-in limits and audit addresses see real clients. If the running web image is older than the checkout, Caddy keeps the ordinary listener and the run prints a warning that visitors' addresses are not yet passed through — pin the matching `TRINITY_IMAGE_TAG` and re-run.
- The first switch restarts Caddy once, so open live views (execution logs, chat streams) reconnect. Later re-runs with an unchanged configuration leave Caddy running. A configuration Caddy rejects is never installed; the previous one keeps serving.
- `/etc/caddy/Caddyfile` belongs to Trinity and is rewritten on every upgrade. **Put your own sites in `/etc/caddy/Caddyfile.d/<name>.caddy`**: the Caddyfile imports every `*.caddy` file there, and Trinity never writes to that directory. If the Caddyfile was edited by hand since Trinity last wrote it (or, on an install from before this check, holds a site Trinity never renders, such as your own hostname), the upgrade **does not replace it**. It prints why, leaves the running configuration serving, and finishes the rest of the upgrade. To apply the new configuration, move your blocks into `Caddyfile.d/`, then re-run with `--caddy-overwrite`; the old file is kept beside it as `Caddyfile.bak-<timestamp>`. To see the file before anything is written, run `sudo ./scripts/deploy/start.sh --provision --cloud <digitalocean|vultr|aws> --caddy-only --dry-run` (`--dry-run` works only with `--caddy-only`; anywhere else it is refused rather than ignored).
- After adding or editing a file in `Caddyfile.d/`, apply it with `sudo ./scripts/deploy/start.sh --provision --cloud <digitalocean|vultr|aws> --caddy-only`, which reloads Caddy when that directory changed (or `sudo systemctl reload caddy`). Keep the directory `0755` and its files `0644`: Caddy runs as the `caddy` user, and a file only root can read is refused before Caddy is touched.

`--caddy-only` remains available for deliberate reconfiguration (for example after changing `PRIVATE_NETWORK_CIDRS`); it applies the same listener check.

**Upgrading an install that runs on SQLite.** Trinity refuses to start until the data moves, and never comes up on an empty database. `start.sh` stops before pulling and prints the copy command; a directly-run compose stack shows the same guidance in `docker compose logs backend`, with the backend unhealthy. Follow `docs/migrations/SQLITE_TO_POSTGRES.md`. The copy never writes to your SQLite file. On a source-built install, build all four platform images (`backend frontend mcp-server scheduler`) before the copy: `start.sh` builds nothing, and a backend-only build leaves the scheduler, MCP server and frontend on the previous release while the stack still reports healthy. To roll the move back, get the previous release's images before you start it again (rebuild all four on a source install; restore the old `TRINITY_IMAGE_TAG` and pull on a hosted one), or the old compose file starts the newer backend image, which refuses SQLite. `update.sh --rollback` does that rebuild for you.

**Upgrading a source-built install on a PostgreSQL container you started by hand.** `docker-compose.prod.yml` now runs that service itself, so the file stops at a render error until you adopt it. The same guide covers it, and no data is copied.

On a Marketplace Droplet or a droplet made by the DigitalOcean install script, where the admin was created in the browser, `.env` carries a blank `ADMIN_PASSWORD` with `ADMIN_PASSWORD_SOURCE=browser`; the re-run honours that marker and never generates a password over the one you chose. Setting a real `ADMIN_PASSWORD` in `.env` before the re-run is the deliberate way to reset it.

### Step 4: Restart Platform Services

> **Use `docker compose restart`, not `down/up`.** `docker compose down` removes the `trinity-agent-network`, which orphans every running agent container — they keep running but lose their network and have to be removed and recreated. `restart` preserves both the agents and the network. The only times to use `down` are: (1) intentional full teardown, (2) recovering from a corrupted compose state.

```bash
# Development
docker compose restart backend frontend mcp-server scheduler

# Production
docker compose -f docker-compose.prod.yml restart backend frontend mcp-server scheduler
```

Services restart in parallel. The backend typically takes 10–20 seconds to become healthy.

### Step 5: Verify

Run the six-probe verification list:

```bash
# 1. Backend
curl -s http://localhost:8000/health
# Expected: {"status":"healthy",...}

# 2. Scheduler
curl -s http://localhost:8001/health
# Expected: {"status":"healthy","active_schedules":N}

# 3. Frontend (HTTP 200)
curl -s -o /dev/null -w '%{http_code}' http://localhost
# Expected: 200

# 4. Redis
docker exec trinity-redis redis-cli ping
# Expected: PONG

# 5. MCP Server
curl -s http://localhost:8080/health
# Expected: 200 OK

# 6. Vector (log aggregation)
docker exec trinity-vector wget -q -O - http://127.0.0.1:8686/health
# Expected: non-empty response
```

All six probes must pass before you declare the upgrade complete.

> Probe 2 as written needs the scheduler's port 8001 on the host, which no compose file publishes — run it from inside the container instead: `docker exec trinity-scheduler curl -sf http://localhost:8001/health`. If your web UI is remapped, probe 3 uses `http://localhost:$FRONTEND_PORT`. A `503` from probe 1 with a `migrations` block names a pending or failed migration — see [Single Server → Database backend](single-server.md#database-backend).

**Confirm the new version is live.** After the probes pass, check that the backend is actually running the build you just deployed:

```bash
curl -s http://localhost:8000/api/version
# Expected: {"version":"<version>","git_commit_short":"<sha>","git_branch":"...","build_date":"...","install_source":"..."}
```

The `git_commit_short`, `git_branch`, `git_commit_subject`, and `build_date` fields report **the code that is actually running**, not merely what was baked in at build time — so a container running mounted source, or one that drifted from its image, is reported honestly rather than claiming the image's commit. If they read `"unknown"` on a source install, the image was built without the deploy script's build args — rebuild with `scripts/deploy/start.sh` to populate them. On a hosted install they describe the commit the release workflow built, which is what you want.

The response also carries `edition` (`oss` or `enterprise`), `enterprise_features`, and `install_source` (how the instance was provisioned — `unknown` on an ordinary install), so you can confirm after an upgrade that the entitlements you expect are actually registered.

The same metadata is visible in the UI via the version chip in the navigation bar (click it for the **Build Info** dialog) and in **Settings → General → Build Info**.

**Note:** JWT tokens are invalidated when the backend restarts. Users with active web UI sessions will need to log in again. MCP clients (Claude Code) will need to reconnect — run `/mcp` in your Claude Code session or restart the client.

**Retention windows do not change on upgrade.** Every install stores its retention windows (execution logs, health checks, soft-deleted agents, backups, …) as explicit per-install settings, written at the values already in force the first time a release boots without them. A new release therefore never widens or narrows what your instance keeps; change a window deliberately under **Settings → Retention** (see [Monitoring](../../operations/monitoring.md)).

---

## Base Image Upgrade (if needed)

The base image bakes in more than its Dockerfile: the agent server (`agent_server/`), the guard hooks (`hooks/`) and `startup.sh` are all copied into it. Rebuild it whenever anything under `docker/base-image/` changed in the release — `scripts/deploy/update.sh` (`trinity update`) does this for you:

```bash
./scripts/deploy/build-base-image.sh
```

On a hosted install there is no separate step — `start.sh --hosted` pulls the release's base image and retags it as `trinity-agent-base:latest` on every run.

**How agents pick it up.** A rebuilt or re-pulled base image is adopted at an agent's next **cold start** — that is, the next time it goes from stopped to running. Trinity compares the running container's image against the current base image and recreates the container when they differ.

What this means in practice:

- A **running** agent is never replaced out from under you. Drift is detected but not acted on until the agent is next started cold.
- **Restart the fleet** (Operations) to roll the new image out: each agent goes through the normal lifecycle, so a drifted agent is recreated and an up-to-date one keeps its container.
- The **system agent** (`trinity-system`) follows the same rule and is deliberately never replaced while running. If its image goes stale you get an operator alert rather than a mid-operation container swap; it adopts the rebuild the next time it is started cold.
- Rebuilding the base image is what makes newly shipped agent-side changes available, and an agent receives them only once it has restarted onto the new image. Until then the agent accepts the new platform's requests and ignores what it does not understand, so an agent-side fix in the release — a security fix included — does not apply to it.

**After every upgrade, restart the fleet** (or stop and start each agent) so agents receive the release's agent-side changes.

**Trinity tells you which agents are behind.** Shortly after the backend starts, and every ten minutes after that, it compares each running agent with the installed base image and keeps **one** alert in the operator queue naming the agents still on an older image. The alert updates as agents are restarted and ends by itself when none are left. It never restarts an agent for you. Ephemeral agents are not listed.

The same alert also appears when the installed base image is itself older than the platform — the case where the update path did not rebuild it, so no agent looks out of date although all of them are. It names the fix: `./scripts/deploy/build-base-image.sh` on a source install, `./scripts/deploy/start.sh --hosted` on a hosted one, then a fleet restart. If the base image has no version label, or Docker cannot be read, nothing is reported as up to date: the backend log says the check could not run.

---

## Agent restart policy (one time, after upgrading)

Agent containers are now created with Docker's `unless-stopped` restart policy, so a host reboot brings them back. Agents created **before** that release still carry Docker's default (`no`) and stay `Exited` after a reboot until they are recreated. The create and recreate paths are fixed, so this population can only shrink — but an active fleet heals itself only as agents happen to be recreated. Run this once after upgrading rather than waiting:

```bash
# Census — which agents are still on `no`
for c in $(docker ps -a --format '{{.Names}}' | grep '^agent-'); do
  docker inspect -f '{{.Name}} {{.HostConfig.RestartPolicy.Name}}' "$c"
done

# One-shot fix — changes the policy without starting a stopped agent
docker ps -a --format '{{.Names}}' | grep '^agent-' | while read -r c; do
  [ "$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$c")" = "no" ] &&
    docker update --restart unless-stopped "$c"
done
```

Use `unless-stopped`, never `always`: Trinity stops an agent through Docker's manual stop, which `unless-stopped` honours, so a quarantined or deliberately stopped agent stays down across a reboot. On the dev compose the `backend`, `frontend` and `redis` services adopt the same policy on the next `docker compose up` (which `start.sh` performs). Two consequences worth knowing: "restarting frequently" alerts for agents now fire (they never could before), and a `docker compose down` leaves every agent in a restart loop rather than merely orphaned — see [Monitoring → Recovery Patterns](monitoring.md#recovery-patterns). Full runbook: [`docs/migrations/AGENT_RESTART_POLICY_2026-09.md`](../../../migrations/AGENT_RESTART_POLICY_2026-09.md).

---

## GitHub token out of agent remotes (automatic, then rotate)

Agents' git remotes no longer carry the GitHub token. Git asks a credential helper for it instead (see [GitHub PAT Setup → How git gets the token](../../integrations/github-pat-setup.md#how-git-gets-the-token)). Existing agents need no manual step:

- About 20 seconds after the backend starts, Trinity cleans the remotes of every running agent once. It cleans each agent again every time that agent starts.
- Each pass installs the helper (including into agents on an older base image), checks that a token still resolves, and only then removes the token from the URL.
- An agent whose only token was inside its remote URL gets that token moved to a private file the helper reads. If Trinity cannot place a replacement, it leaves the URL alone and files an operator-queue alert, *A git remote still carries an embedded credential*. Give that agent its own token on its **Git** tab and the next start finishes the job.
- A pass that cannot read an agent's workspace — usually a workspace ownership or permissions problem — files a separate alert, *Trinity could not check this agent's git remotes*. Check that agent's remotes by hand.

Then rotate the platform GitHub token. Backups, log archives, and container logs from before the upgrade can still contain it. Rotation is mandatory if the cleanup reports a token in a committed `.gitmodules` file, because that token is already in the repository's history. Full runbook, including how to verify an agent: [`docs/migrations/GIT_REMOTE_TOKEN_SCRUB_2026-09.md`](../../../migrations/GIT_REMOTE_TOKEN_SCRUB_2026-09.md).

## Agent SSH ports move to loopback (on recreate)

Each agent's SSH port (2222–2262) is now published on `127.0.0.1` by default, not on every interface. The backend applies the binding when it creates or recreates an agent, so agents created before the upgrade keep the old all-interfaces binding until they are recreated. The SSH grant response says, for each agent, which host to use. To reach agents directly over a VPN instead, set `AGENT_SSH_BIND_ADDRESS` (and `SSH_HOST`) to that interface's IP before recreating them. See [Hardening](hardening.md) and the [`.env` reference](single-server.md#env-reference).

## OpenCode agents with a provider address in `.env` (one time, after upgrading)

An OpenCode agent no longer takes a provider's address from its own `.env` (`OPENCODE_PROVIDER_<ID>_BASE_URL`, `OPENCODE_PROVIDER_<ID>_NPM`, `OPENCODE_OLLAMA_BASE_URL`), because the agent can write that file. Nothing moves an existing line into the new per-agent setting, for the same reason. Until the owner sets it, a turn on such a provider is refused with a reason that names the provider and the setting; an Ollama agent falls back to the platform's Ollama address, and an `openrouter/…` turn goes to OpenRouter itself. For each affected agent, its owner checks the address in the agent's `.env`, enters the provider name and that address under the agent's **Settings → General → Your own model provider**, stops and starts the agent, and removes the address line from `.env`. An agent has one provider of its own, so if its `.env` has lines for two, the owner removes all the lines of the other. Steps, the naming rule and what to do about a proxy for Anthropic, OpenAI or OpenRouter: [Agent Runtimes → OpenCode agents](../../agents/agent-runtimes.md#opencode-agents).

## OpenCode agents on Azure, Bedrock, Vertex, Snowflake, Cloudflare or GitLab (one time, after upgrading)

On an OpenCode agent, the account, project, region or instance of the turn's model provider comes from the owner's setting or the agent's container, not from the agent's files ([what this does not cover](../../agents/agent-runtimes.md#opencode-agents)). This needs the new base image and a stop and start of each OpenCode agent. After that, if an agent's model is on one of these providers and its `.env` is the only place that names the account (`AZURE_RESOURCE_NAME`, `AWS_REGION`, `GOOGLE_VERTEX_PROJECT`, `SNOWFLAKE_ACCOUNT`, `CLOUDFLARE_ACCOUNT_ID`, `GITLAB_INSTANCE_URL` and the like), its turns are refused, with the reason, until its owner sets the value. Nothing copies the value from `.env`, because the agent can write that file. The owner checks it, enters it under the agent's **Settings → General → Your own model provider**, and stops and starts the agent. The provider's key stays in `.env`. Agents on other providers are not affected and keep these names for their own tools.

Three more things to check:

- **`google-vertex` with `GOOGLE_VERTEX_API_KEY` in `.env`.** That key is no longer used on these turns. Give the agent a service account (`GOOGLE_APPLICATION_CREDENTIALS`); without one its turns are refused.
- **Azure.** `ANTHROPIC_API_KEY` is not available during a turn on Azure, to the agent's own tools either.
- **An address with a `${NAME}` placeholder.** If the owner saved one as their own model provider before this version, every turn of that agent is refused, on other providers too, until the owner enters the whole address again in the same setting and stops and starts the agent.

The fields: [Agent Runtimes → OpenCode agents](../../agents/agent-runtimes.md#opencode-agents).

---

## Rollback

If something goes wrong after the upgrade:

### 1. Stop platform services

```bash
# Development
docker compose stop backend frontend mcp-server scheduler

# Production
docker compose -f docker-compose.prod.yml stop backend frontend mcp-server scheduler

# Hosted
docker compose -f docker-compose.hosted.yml stop backend frontend mcp-server scheduler
```

### 2. Restore the database backup

Remove any journal sidecars beside the target first — a leftover `-wal`/`-shm`/`-journal` file belongs to the old database and must not be replayed against the restored one:

```bash
# Development (named volume)
docker run --rm \
  -v trinity_trinity-data:/data \
  -v ~/backups:/backup \
  alpine sh -c "rm -f /data/trinity.db-wal /data/trinity.db-shm /data/trinity.db-journal && \
    cp /backup/trinity-<timestamp>.db /data/trinity.db"

# Production / hosted (bind mount — adjust path)
rm -f /srv/trinity-data/trinity.db-wal /srv/trinity-data/trinity.db-shm /srv/trinity-data/trinity.db-journal
cp ~/backups/trinity-<timestamp>.db /srv/trinity-data/trinity.db
```

### 3. Check out the previous version

```bash
# Source install
git checkout <previous-sha>
# or
git checkout <previous-tag>

# Hosted install — the previous tag, in .env (last line wins) and in the checkout
echo 'TRINITY_IMAGE_TAG=v0.9.0' >> .env
git checkout v0.9.0
```

**A hosted install on the bundled PostgreSQL cannot roll back to v0.9.5 or earlier.** Those releases' `docker-compose.hosted.yml` has no `postgres` service, so the backend would start without its database. The data stays in the `trinity_postgres-data` volume; roll forward again instead. An install that stayed on SQLite (`DATABASE_URL=` empty) rolls back normally. To restore a PostgreSQL backup, see [Backup and Restore](backup-and-restore.md).

### 4. Rebuild and restart

```bash
# Source install
docker compose build --no-cache backend frontend mcp-server scheduler
docker compose restart backend frontend mcp-server scheduler

# Hosted install — re-pulls the previous images and starts the stack
./scripts/deploy/start.sh --hosted
```

On a Caddy-fronted install, rolling back to a release **older than the one that added the PROXY-protocol listener** leaves Caddy pointed at a port the older web image does not have, because older releases do not re-render Caddy on upgrade. Re-render it from the rolled-back checkout, which writes the ordinary listener: `sudo ./scripts/deploy/start.sh --provision --cloud <digitalocean|aws|vultr> --caddy-only`. If that checkout's `start.sh` has no `--caddy-only`, change each `reverse_proxy` in `/etc/caddy/Caddyfile` back to `127.0.0.1:8081` without a `transport` block, run `caddy validate --config /etc/caddy/Caddyfile`, then `sudo systemctl restart caddy`.

### 5. Run the six-probe verification to confirm rollback succeeded.

---

## Automation

The [Ops Agent](ops-agent.md)'s `/update` skill runs this procedure end to end: back up, pull, rebuild the four platform images, restart, verify, and flag a stale base image. On a hosted install (`COMPOSE_FILE=docker-compose.hosted.yml`) it builds nothing: it checks out the release tag matching the server's `TRINITY_IMAGE_TAG` and runs `start.sh --hosted`, so set the new tag in the server's `.env` first. It then reports which database the backend runs on, so you can confirm that did not change.

---

## See Also

- [Backup and Restore](backup-and-restore.md) — Detailed backup procedures
- [Monitoring](monitoring.md) — Six-probe health check and recovery patterns
- [Single-Server Deployment](single-server.md) — Initial setup reference, source and hosted
