# Single-Server Deployment

Run Trinity on a Linux VPS or dedicated server with a stable URL. Two install methods share one `.env` contract, one installer and one set of day-two procedures:

- **Option A — prebuilt images** (`./scripts/deploy/start.sh --hosted`): every platform image and the agent base image are pulled from GHCR. A fresh VM is serving in about two minutes. **This is the path you want on a server.**
- **Option B — build from source** (`docker compose -f docker-compose.prod.yml`): the server compiles its own images, including the ~1.9 GB agent base image (5–10 minutes). Use it when you carry local patches or the enterprise overlay.

Both use the production compose shape: no hot-reload, health checks and `unless-stopped` restart policies on every service, Redis off the agent network. The cloud paths are Option A with the machine prepared for you: on DigitalOcean, the [Marketplace 1-Click](#digitalocean-marketplace-1-click) (a snapshot with the images already pulled) and the [installer script](#digitalocean-installer-script) (creates a stock Droplet from your terminal); on AWS, a script install on your own EC2 instance or the CloudFormation template ([Deploy on AWS](aws.md)); on [Vultr](#vultr), the same script. Each provisions Docker, Caddy with an HTTPS certificate for the instance's own IP, and a host firewall before running the same `start.sh --hosted`.

## Prerequisites

- Linux server (Ubuntu 22.04 LTS or later recommended), **8 GB RAM recommended** (4 GB runs the platform with one or two agents) — size it from how many agents run at once; see [Sizing Your Server](capacity-planning.md)
- Docker Engine 24+ and the Docker Compose plugin (`docker compose` — no hyphen)
- A domain or subdomain pointing to your server's IP (e.g., `trinity.your-domain.com`), or a plan for private access — see [TLS on a bare VM](#tls-on-a-bare-vm)
- `openssl` on the server for secret generation
- Outbound HTTPS access from the server (image pulls from `ghcr.io`, Anthropic API calls)

## Which compose files go together

Trinity ships **three complete stacks**, not one base file plus overlays. `docker-compose.prod.yml` and `docker-compose.hosted.yml` are standalone: each restates the hardening (`security_opt`, `group_add`, `cap_drop`) because nothing else supplies it.

| Install | Command | Where `/data` lives |
|---|---|---|
| Dev (source build, localhost) | `./scripts/deploy/start.sh` — i.e. `docker compose up -d` (auto-merges `docker-compose.override.yml` if present) | named volume `trinity-data`; the database is in the named volume `postgres-data` |
| Production (source build) | `docker compose -f docker-compose.prod.yml up -d` (+ `-f docker-compose.prod.enterprise.yml` with the enterprise submodule) | bind mount `${TRINITY_DATA_PATH:-./trinity-data}`, plus the named volume `postgres-data` for the bundled PostgreSQL |
| Hosted (prebuilt GHCR images) | `./scripts/deploy/start.sh --hosted` — day-two: `docker compose -f docker-compose.hosted.yml …` | bind mount `${TRINITY_DATA_PATH:-./trinity-data}`, plus the named volume `postgres-data` for the bundled PostgreSQL |

The remaining files are narrow overlays and never a third stack: `docker-compose.override.example.yml` (the Docker Desktop Vector log source — `start.sh` copies it to `docker-compose.override.yml` on Docker Desktop and appends it by name under `--hosted`), `docker-compose.gitea.yml` (dev-only: a local Gitea for git-sync testing, layered on the dev file), `docker-compose.prod.enterprise.yml` (layers the private enterprise submodule onto prod), and `docker-compose.sibling.yml` (a Redis-only stack for integration tests).

**Never stack the dev file under prod or hosted** (`-f docker-compose.yml -f docker-compose.prod.yml`). Compose concatenates list-type keys, so the combination either fails validation on the duplicated hardening entries (Compose ≥ 2.24) or, on older versions, silently gives the frontend two host mappings for one port and it never joins its network.

**Never run a bare `docker compose up -d` on a production host.** It loads the dev file, whose `/data` is the named volume, and boots a healthy-looking backend on an empty database while the real one sits untouched in `TRINITY_DATA_PATH`. `start.sh` refuses this crossing in both directions and prints the file set the host was installed with (`quickstart.sh` is an alias for `start.sh`, so it inherits the refusal). If both stores already exist — the state a wrong-file start leaves behind — `start.sh` warns which one it is about to use rather than staying silent.

## Option A: Prebuilt images (recommended)

```bash
git clone https://github.com/abilityai/trinity.git && cd trinity
cp .env.example .env
# Set ADMIN_PASSWORD, ANTHROPIC_API_KEY, FRONTEND_URL / PUBLIC_CHAT_URL, and an email provider (see the .env sections below)

# Pin the release you want, in .env — `latest` moves on every Trinity release,
# so an unpinned install turns your next re-run into an unscheduled upgrade.
echo 'TRINITY_IMAGE_TAG=v1.1.0' >> .env

./scripts/deploy/start.sh --hosted --unattended
```

What `--hosted` changes, and nothing else:

- **Compose file.** `docker-compose.hosted.yml` — `docker-compose.prod.yml` with every `build:` block replaced by a GHCR `image:` reference. Same ports, volumes, networks, `.env` keys and security posture; a CI guard fails the build if the two files ever disagree.
- **Database.** Like the prod file, the hosted file runs a bundled PostgreSQL service (`trinity-postgres`, `postgres:16-alpine`, on the platform network only — agents cannot reach it). `start.sh --hosted` generates `POSTGRES_PASSWORD` and writes `DATABASE_URL` into `.env`. An install with data in `trinity.db` is refused until it moves. See [Database backend](#database-backend).
- **Image tag.** `TRINITY_IMAGE_TAG` selects the image set (default `latest`). Precedence: a value in the shell or CI → `.env` → `latest`. Put it in `.env`: that is where the pin survives a reboot and whoever runs the next upgrade. Each release publishes `v1.1.0`, `1.1.0`, `1.1`, `latest` and `sha-<short>` for one digest, so either version spelling works. A pre-release tag (for example `v1.1.0-rc3`) publishes its own tags but never moves `latest`.
- **Agent base image.** The backend creates agent containers from the local tag `trinity-agent-base:latest`, which is not a compose service. `start.sh --hosted` pulls `ghcr.io/abilityai/trinity-agent-base:<tag>` and tags it locally before bringing the stack up. A bare `docker compose -f docker-compose.hosted.yml up -d` starts a platform that cannot create a single agent and does not fail until the first agent-create.
- **No fallback to building.** A failed pull is fatal and the message names the likely causes: the tag is not published (check the release list), the GHCR package is private (`denied` / `unauthorized` — a publishing fault, report it), or no route to `ghcr.io`. Drop `--hosted` to build from source instead.
- **Tunnel.** A non-empty `TUNNEL_TOKEN` in `.env` starts the `cloudflared` service (`--profile tunnel`) and persists `COMPOSE_PROFILES=tunnel` to `.env`, so later bare `docker compose -f docker-compose.hosted.yml stop` / `logs` commands act on the tunnel container too. See [Public Access](public-access.md).
- **Build provenance.** Not stamped from your checkout — `GET /api/version` reports the commit the release workflow built.

Everything else — secret generation, the `ADMIN_PASSWORD` contract, `DOCKER_GID` detection, the data-directory ownership fix, the 180-second serving poll and the next-steps card — is the same `start.sh` behaviour described in [Local Development → Start Services](local-development.md#4-start-services).

**Pull-only means it does not build — not that it needs nothing on disk.** The hosted compose mounts `./config/agent-templates`, `./config/process-templates`, `./config/process-docs`, `./config/manifests`, `./config/vector.yaml` and `./config/otel-collector.yaml` from the checkout, and `/data` is the `${TRINITY_DATA_PATH:-./trinity-data}` bind mount. Handed to a managed host or a compose catalogue without the repository, Docker creates each of those as an empty directory: the template catalog is empty and the bundled example system (`TRINITY_DEFAULT_SYSTEM_MANIFEST=bundled`) finds no manifest, with no error at install time. Keep the checkout beside the compose file.

**Converting an existing source install in place is not a drop-in.** The dev stack keeps `/data` in the named volume `trinity-data`; hosted (like prod) binds `${TRINITY_DATA_PATH:-./trinity-data}`. `start.sh --hosted` detects a dev volume with no bind-mount database, refuses, and prints the copy command (`docker compose stop`, then copy the volume contents into the directory, then re-run). Set `TRINITY_DATA_PATH` to a new directory to deliberately start fresh.

Day-two commands on a hosted install (note the explicit `-f` — hosted opts out of compose's default file merge):

```bash
docker compose -f docker-compose.hosted.yml ps
docker compose -f docker-compose.hosted.yml logs -f backend
./scripts/deploy/stop.sh                       # runs `stop`, never `down`; detects the hosted file itself
./scripts/deploy/start.sh --hosted             # start again — and the upgrade command (see Upgrading)
```

Upgrading a hosted install is a re-run of `start.sh --hosted` with a new `TRINITY_IMAGE_TAG`, never a bare `docker compose pull` (which skips the agent base image and leaves agents on the old runtime) — see [Upgrading → Hosted installs](upgrading.md#hosted-pull-only-installs).

## Option B: Build from source

### 1. Clone the Repository

```bash
git clone https://github.com/abilityai/trinity.git
cd trinity
```

### 2. Configure `.env`

```bash
cp .env.example .env
```

`start.sh` has no production-compose mode: without `--hosted` it starts the **dev** stack. A source-built production install is therefore brought up with `docker compose -f docker-compose.prod.yml` directly, and you generate the secrets yourself. Every variable in the tables below is forwarded by `docker-compose.prod.yml` (and by the hosted file — the two agree by construction).

#### Security-critical (must be set before first boot)

| Variable | How to generate | Notes |
|---|---|---|
| `SECRET_KEY` | `openssl rand -hex 32` | JWT signing key. Never reuse across instances. |
| `ADMIN_PASSWORD` | Choose a strong password | Minimum 12 characters. Drives both `admin` login and the MCP server's legacy auth path. **Required** — `docker-compose.prod.yml` refuses to render if it is unset or blank. (`docker-compose.hosted.yml` refuses only an unset one; a blank is accepted solely for the marketplace browser-claim path, marked `ADMIN_PASSWORD_SOURCE=browser`.) |
| `ADMIN_USERNAME` | Optional, default `admin` | The admin account's username. Forwarded by all three compose files. |
| `CREDENTIAL_ENCRYPTION_KEY` | `openssl rand -hex 32` | Encrypts OAuth tokens, channel bot tokens, subscription credentials and the credential-bearing platform settings. **If lost, all encrypted credentials become unrecoverable.** |
| `INTERNAL_API_SECRET` | `openssl rand -hex 32` | Authenticates scheduler-to-backend calls. Set it explicitly — do not rely on the `SECRET_KEY` fallback. |
| `AGENT_AUTH_SECRET` | `openssl rand -hex 32` | Master secret the backend derives each agent's in-container auth token from. **Never rotate** — every running agent's token stops working until the agent is recreated. |
| `REDIS_PASSWORD` | `openssl rand -hex 24` | Admin/`default` ACL user. Used for recovery and ad-hoc ops. |
| `REDIS_BACKEND_PASSWORD` | `openssl rand -hex 24` | Runtime ACL user for `backend` and `scheduler` containers. Embedded in `REDIS_URL` at compose render time. **Required** — compose refuses to render without it. |
| `POSTGRES_PASSWORD` | `openssl rand -hex 24` | Password of the bundled PostgreSQL. **Required** — compose refuses to render without it. Keep it: a lost password cannot be regenerated for an existing database. |
| `DOCKER_GID` | GID of `/var/run/docker.sock` as a container sees it | Compose falls back to `999` (the Debian/Ubuntu `docker` group). Set it if your host's socket group differs (`stat -c '%g' /var/run/docker.sock`); `start.sh` detects it for hosted installs. |

Generate the hex secrets at once:

```bash
echo "SECRET_KEY=$(openssl rand -hex 32)"
echo "CREDENTIAL_ENCRYPTION_KEY=$(openssl rand -hex 32)"
echo "INTERNAL_API_SECRET=$(openssl rand -hex 32)"
echo "AGENT_AUTH_SECRET=$(openssl rand -hex 32)"
echo "REDIS_PASSWORD=$(openssl rand -hex 24)"
echo "REDIS_BACKEND_PASSWORD=$(openssl rand -hex 24)"
echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)"
```

Paste the output into `.env`.

#### Redis security note

Trinity uses two separate Redis passwords by design. `REDIS_BACKEND_PASSWORD` is the runtime credential embedded in `REDIS_URL` for the `backend` and `scheduler` containers. Even if a platform container were compromised and this password leaked, it does **not** grant access to destructive Redis commands (`FLUSHALL`, `CONFIG`, `SHUTDOWN`, etc.) — those require `REDIS_PASSWORD`. See `docs/migrations/REDIS_AUTH.md` for details on the ACL design.

#### Required for agent functionality

| Variable | Notes |
|---|---|
| `ANTHROPIC_API_KEY` | Required for agents to run Claude. Can be left blank. The setup steps that open the first time you log in ask for a Claude subscription token or an Anthropic API key, and Trinity cannot run agents until one is set. |
| `GITHUB_PAT` | Required to clone private GitHub template repos. |

#### Required for production access

| Variable | Notes |
|---|---|
| `FRONTEND_URL` | Your public-facing domain (e.g., `https://trinity.your-domain.com`). Used for OAuth redirect callbacks and email verification links. |
| `PUBLIC_CHAT_URL` | The externally reachable URL for public chat links, the A2A agent card and paid-agent URLs. Often the same as `FRONTEND_URL`. Leave blank if all users access via VPN. Telegram and WhatsApp webhooks read only the **Public URL** under **Settings → General**, not this variable. Schedule webhook URLs take the host you opened Trinity on — see [Public Access](public-access.md). |
| `FRONTEND_PORT` | Host port the web UI binds (default `80`). Honoured by the prod and hosted compose files as well as dev. |
| `TRINITY_DATA_PATH` | Bind-mount directory for `/data` (see [Data path](#data-path)). |

#### Email authentication

Email login is enabled by default. Set at least one email provider:

| Variable | Notes |
|---|---|
| `EMAIL_PROVIDER` | `resend` (recommended), `sendgrid`, `smtp`, or `console` (sends no email — dev only; it prints the mail to the backend log only with `EMAIL_CONSOLE_LOG_BODY=true`, which `docker-compose.yml` alone passes through). `.env.example` ships `console`; the compose default when the line is absent is `resend`. |
| `RESEND_API_KEY` | Required when `EMAIL_PROVIDER=resend`. Get from [resend.com](https://resend.com/api-keys). |
| `SENDGRID_API_KEY` | Required when `EMAIL_PROVIDER=sendgrid`. |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASSWORD` | Required when `EMAIL_PROVIDER=smtp`. |
| `SMTP_FROM` | From address for verification emails (e.g., `noreply@your-domain.com`). |

#### Optional integrations

| Variable | Notes |
|---|---|
| `SLACK_CLIENT_ID` / `SLACK_CLIENT_SECRET` / `SLACK_SIGNING_SECRET` | Slack OAuth and channel adapter. The client id/secret are read by the prod and hosted files only. |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Google Workspace OAuth. |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | GitHub OAuth (prod and hosted only). |
| `NOTION_CLIENT_ID` / `NOTION_CLIENT_SECRET` | Notion OAuth (prod and hosted only). |
| `GEMINI_API_KEY` | Platform image generation, voice chat, voice transcription. |
| `TUNNEL_TOKEN` | Cloudflare Tunnel token — see [Public Access](public-access.md). |

#### Data path

The prod and hosted compose files use a bind-mount directory for `/data` — automatic backups, shared files and log archives — instead of a named Docker volume. The database itself is in the `postgres-data` volume:

```
TRINITY_DATA_PATH=./trinity-data
```

The default `./trinity-data` is relative to the repo root. Use an absolute path on a server for clarity:

```
TRINITY_DATA_PATH=/srv/trinity-data
```

Create the directory before starting, owned by UID 1000 (the backend and scheduler run as a non-root user and cannot write to a root-owned directory; `start.sh` does this step for hosted installs):

```bash
mkdir -p /srv/trinity-data && sudo chown -R 1000:1000 /srv/trinity-data
```

The automatic database backups land in `backups/` under this directory — see [Backup and Restore](backup-and-restore.md).

#### Database backend

SQLite reached **end-of-support on September 1, 2026**, and the Trinity images refuse to boot on it. **PostgreSQL is the backend for every server install.**

Both server files run the bundled PostgreSQL service. `start.sh --hosted` generates `POSTGRES_PASSWORD`; running `docker-compose.prod.yml` directly, set it yourself (`openssl rand -hex 24`), because the file does not render without it. The `DATABASE_URL` value in `.env` selects the database:

| `.env` | Database |
|---|---|
| No `DATABASE_URL` line | The bundled PostgreSQL |
| `DATABASE_URL=postgresql://…` | That server — bundled or one you operate |
| `DATABASE_URL=` (present, empty) | SQLite, refused |

An existing install with data in `trinity.db` refuses to boot rather than come up on an empty database. Move it with the copy command in `docs/migrations/SQLITE_TO_POSTGRES.md`. A PostgreSQL container you started by hand must adopt the bundled service: the same guide covers it, and no data is copied.

Notes for both server files:

- Both the backend and the scheduler pick it up (`DB_POOL_SIZE` and `DB_MAX_OVERFLOW` tune the pool; defaults 10 and 20).
- A fresh PostgreSQL database is initialized automatically on first boot (Alembic-managed migrations).
- **Migrating an existing SQLite instance?** Follow `docs/migrations/SQLITE_TO_POSTGRES.md`. The copy never writes to your SQLite file.
- On PostgreSQL, the automatic backups are `pg_dump` archives, and a manual backup is `pg_dump` too — never a copy of `trinity.db`. See [Backup and Restore](backup-and-restore.md).

On every backend boot, a versioned migration runner brings the schema up to date (the bespoke SQLite runner or Alembic for PostgreSQL). The runner is crash-safe and concurrency-safe: a cross-process lock serialises it so multiple workers and the scheduler cannot race each other, and table rebuilds run inside a transaction that rolls back cleanly on a mid-migration crash. If a migration is still pending or has failed, the backend's `/health` endpoint returns `503` with a `migrations` block naming where the schema stands — on PostgreSQL `current` and `head` (the revision the database is at and the one this release ships), on SQLite `applied`, `expected` and `first_pending` — so a 503 from `curl http://localhost:8000/health` during an upgrade is actionable, not opaque. On SQLite, the backend takes a `pre-migration-<timestamp>.db` copy into `backups/` before any migration runs.

### 3. Build the Base Agent Image

```bash
./scripts/deploy/build-base-image.sh
```

This builds `trinity-agent-base:latest` — the image every agent container inherits. Required before you can create any agents. Takes 5–10 minutes on first build.

### 4. Build and Start Platform Services

```bash
docker compose -f docker-compose.prod.yml build
docker compose -f docker-compose.prod.yml up -d
```

This starts: `backend`, `frontend`, `postgres`, `redis`, `mcp-server`, `scheduler`, `vector`, and `otel-collector`, plus a one-shot `trinity-logs-init` container that prepares the log directory and exits.

The `cloudflared` tunnel service is **not started** by default — it requires an explicit `--profile tunnel` flag. See [Public Access](public-access.md).

## First Login

Open your domain (or `http://your-server-ip`, or `http://your-server-ip:$FRONTEND_PORT`) in a browser. Log in with:
- **Username:** `admin` (or `ADMIN_USERNAME` if you changed it)
- **Password:** the `ADMIN_PASSWORD` you set in `.env` (change it later under **Settings → General → Password**, then update `.env` to match. The backend re-applies `ADMIN_PASSWORD` only when the value in `.env` changes, so setting a new value there and recreating the backend with `docker compose -f <file> up -d backend` resets it; a plain `restart` does not re-read `.env`)

There is no setup wizard on a server install: setting `ADMIN_PASSWORD` provisions the admin account during startup, and the unauthenticated first-run form refuses to run once a usable admin exists. The exceptions are installs that deliberately boot with no admin: a Marketplace 1-Click Droplet created without a password, claimed in the browser — see [DigitalOcean 1-Click](#digitalocean-marketplace-1-click) — and an AWS install without one, claimed with the EC2 instance ID — see [Deploy on AWS](aws.md). What you see instead is the Dashboard with a fresh install's starter fleet and the first-run setup sequence — a **Sign-in email** step (so you can log in with email + password), the required **Connect a model** step, and optional keys — see [First-Time Setup](../../getting-started/setup.md).

After login, go to **Settings → Access → Email Whitelist** to allow team members to log in via email verification.

## Connect from Claude Code

Create an MCP API key:
1. Log in to the web UI
2. Go to **Settings → MCP Keys**
3. Create a new key and copy it

Then connect from your Claude Code session:

```bash
/trinity:connect
# URL: https://trinity.your-domain.com/mcp   (the production frontend proxies /mcp to the MCP server)
#      or http://your-server:8080/mcp        (the MCP server's own port, where it is reachable — a fresh install publishes it on 127.0.0.1 only)
# API Key: (your MCP API key)
```

The `/mcp` proxy on the production nginx means an install that exposes only ports 80/443 — a tunnel, a reverse proxy, the DigitalOcean 1-Click — still serves MCP at the same hostname as the web UI. It answers clients outside the server only while **External MCP access** is on (**Settings → MCP Keys**, admin); a fresh install starts with it off, so turn it on before you connect — see [MCP Server](../../integrations/mcp-server.md#external-mcp-access). **Settings → MCP Keys → MCP Server URL** sets the URL the UI shows to users; leave it empty to derive it from the hostname.

## Restart vs. Down

> **Use `docker compose restart`, not `down/up`.** `docker compose down` removes the `trinity-agent-network`, which orphans every running agent container — they keep running but lose their network and have to be removed and recreated. `restart` preserves both the agents and the network. The only times to use `down` are: (1) intentional full teardown, (2) recovering from a corrupted compose state.

```bash
# Correct way to restart platform services
docker compose -f docker-compose.prod.yml restart backend frontend mcp-server scheduler
# Hosted installs
docker compose -f docker-compose.hosted.yml restart backend frontend mcp-server scheduler

# Full stop (agents will need to be restarted/recreated)
docker compose -f docker-compose.prod.yml down
```

Since agent containers are created with Docker's `unless-stopped` restart policy, a `down` no longer leaves them merely orphaned: dockerd retries each one in a backoff loop against a network that no longer exists, and the roster shows them as stopped while it churns. Recovery: `docker compose -f <file> up -d` (recreates the network), then `docker rm -f` each stale agent container and start it again from the UI (or **Fleet Restart** on the mobile admin page, which restarts every running agent) — the workspace volume holds the agent's data and is untouched by a container removal.

`./scripts/deploy/stop.sh` runs `stop`, never `down`, and reads the running stack's compose label to pick `docker-compose.hosted.yml` when needed. It does **not** detect a source-built production stack — on one of those, use the explicit `docker compose -f docker-compose.prod.yml stop`.

### Host reboots

Every platform service carries `restart: unless-stopped`, and so does every agent container Trinity creates, so a host reboot brings the whole fleet back. An agent you stopped on purpose (Stop, quarantine, emergency stop) stays stopped — that is the difference between `unless-stopped` and `always`. Agent containers created before this policy shipped keep Docker's default (`no`) until they are recreated; the one-shot sweep is in [Upgrading → Agent restart policy](upgrading.md#agent-restart-policy-one-time-after-upgrading).

## Verify Service Health

After starting, verify all services are healthy:

```bash
# Backend: up, with a complete schema
curl -s http://localhost:8000/health

# Backend: database, Redis and Docker reachable (503 names the one that is not)
curl -s http://localhost:8000/health/ready

# Scheduler
curl -s http://localhost:8001/health

# Frontend
curl -s -o /dev/null -w '%{http_code}' http://localhost

# Redis
docker exec trinity-redis redis-cli ping

# MCP Server
curl -s http://localhost:8080/health

# Vector
docker exec trinity-vector wget -q -O - http://127.0.0.1:8686/health
```

The scheduler's port 8001 is not published to the host by either server compose file — probe it from inside the container instead: `docker exec trinity-scheduler curl -sf http://localhost:8001/health`. See [monitoring.md](monitoring.md) for the full monitoring guide.

## TLS on a bare VM

Trinity serves plain HTTP and terminates TLS **outside** the application. There is no HTTPS listener in any compose file and no auto-certificate step, so pick one of these before putting an instance on a public address:

| Path | What it gives you | When to use it |
|---|---|---|
| **Tunnel** (Cloudflare Tunnel — set `TUNNEL_TOKEN` in `.env`) | HTTPS at a real hostname, no inbound ports open at all | The default for a public instance. Nothing to renew. |
| **Private network** (Tailscale / WireGuard / VPC) | Encrypted transport, instance not on the public internet | HTTP over a WireGuard tunnel is encrypted — this is a finished posture, not a compromise. |
| **Reverse proxy you run** (Caddy / nginx + Let's Encrypt) | HTTPS at your own domain | You already operate a proxy, or you need a domain the tunnel can't serve. |

Plain HTTP on a public IPv4 with none of the above is the one combination to avoid: credentials and JWTs cross the network in the clear. An instance prepared by `start.sh --provision` — the DigitalOcean 1-Click and installer script below, an [AWS](aws.md) install, or a [Vultr](#vultr) install — is the deliberate exception: it ships its own Caddy with a short-lived certificate for the instance's IP, and the first-run setup then prompts you to add a domain and a tunnel. Tunnel setup: [Public Access](public-access.md).

## DigitalOcean Marketplace 1-Click

The Trinity 1-Click is a Droplet image with Docker, Caddy, ufw and a pinned Trinity release already pulled — Option A baked into a snapshot, so first boot pulls nothing.

Find it on the [DigitalOcean Marketplace](https://marketplace.digitalocean.com/apps/trinity), or search **Trinity** under **Marketplace** when you create a Droplet in the control panel. Pick a region and a size from the table below, then create the Droplet. Trinity is free; DigitalOcean bills you for the Droplet.

Prefer your own terminal? `trinity-do-create.sh` gives the same result — see [Deploy on DigitalOcean](digitalocean.md). The sections below (first boot, sign-in, managing the Droplet) apply to both, with three differences: an installer Droplet takes about six minutes rather than ninety seconds (it installs and pulls everything on first boot), records `do-script` instead of `do-marketplace` as its provenance, and has no login banner.

### Sizing

| Use case | RAM | vCPU | Boot disk |
|---|---|---|---|
| Evaluation — platform plus 1–2 agents | 4 GB | 2 | 50 GB |
| **Start here** — up to about 8 agents, about 2 runs at a time | **8 GB** | **4** | **80 GB** |
| Busy fleet — several agents running at once | 16 GB | 4–8 | 150 GB |

For heavier workloads and larger fleets, and how to estimate your own, see [Sizing Your Server](capacity-planning.md).

The baked images occupy a significant share of the disk before any agent exists; agent workspaces grow from there. Disk can be increased on a running Droplet, never decreased.

On a 2-vCPU size, an agent configured for more CPUs than the host has runs at the host's count instead: Docker refuses a CPU limit above the host's CPU count, so Trinity caps it and logs a warning. The built-in system agent asks for 4 CPUs and is capped the same way.

### What first boot does

First boot runs once per Droplet, about ninety seconds, with no input from you:

1. **Admin account** — **none is created.** Unless you supplied a password through user-data (below), `ADMIN_PASSWORD` stays blank and `ADMIN_PASSWORD_SOURCE=browser` records that this is deliberate; the first person to open the instance creates the admin in the browser. Nothing is generated, so nothing is printed.
2. **`.env`** — written at `/opt/trinity/.env` with `FRONTEND_PORT=8081` (the web UI moves off `:80` so Caddy can own 80/443), `TRINITY_IMAGE_TAG=<the baked release>`, `TRINITY_INSTALL_SOURCE=do-marketplace` (the install-provenance marker) and `FRONTEND_URL=https://<droplet-ip>`. `start.sh` generates the remaining secrets as on any install.
3. **Firewall** — ufw allows 22, 80 and 443 only. Docker publishes container ports past ufw, so a separate `DOCKER-USER` rule set (re-applied by a systemd unit on every boot) drops **everything** arriving at a container from off-box, whatever the port — there is no port list to keep in step with the compose file. It also blocks containers from reaching the cloud metadata service, so an agent cannot read the Droplet's user-data. Everything you use is served by Caddy on 80/443.
4. **Caddy** — a Caddyfile for `https://<droplet-ip>` with a Let's Encrypt short-lived IP certificate (about six days, renewed automatically), reverse-proxying to the web UI on `127.0.0.1:8081`; `http://` redirects to `https://`. A second catch-all site issues a certificate on demand for the domain you later save as the Public URL (and refuses every other name). First boot verifies the IP certificate was actually issued and records the result — the login banner prints `http://` if it was not.
5. **Trinity** — `./scripts/deploy/start.sh --hosted --unattended` from `/opt/trinity`.

### Claim the admin account

Open `https://<droplet-ip>` as soon as the Droplet is up. You land on a **Create your admin account** form: enter your email (it becomes your sign-in identity), choose a password (12+ characters with uppercase, lowercase, a digit and a special character), and you are signed straight in. No terminal, no console, no password to copy. Creating the admin also deploys the built-in system agent (`trinity-system`) in the background, so it appears on the Dashboard shortly after you sign in.

> **The window between creating the Droplet and that first visit is the accepted risk of this path: anyone who finds the IP first can claim the instance.** It holds nothing at that moment and can simply be destroyed and recreated. To keep the window short, open the URL right after creating the Droplet (first boot takes about ninety seconds), or restrict port 443 to your own IP with a cloud firewall until you have claimed it (leave 80 open — Let's Encrypt validates the IP certificate over it, and it serves only a redirect). If a Droplet you have never opened shows the **login** page instead of the form, someone else got there first: destroy it and create another.

To skip the claim window, choose the password before first boot. Paste this into **Additional Options → Startup scripts** when creating the Droplet:

```yaml
#cloud-config
write_files:
  - path: /etc/trinity/admin-password
    permissions: '0600'
    content: "your-password-here"
```

It must be `#cloud-config` with `write_files`, not a shell script — a shell script runs after first boot has already started Trinity. The file is shredded once the password has been read, the admin is provisioned at boot, and the form never appears; sign in as `admin` with that password.

The login banner (Droplet → Console) prints the URL to open, whether HTTPS came up, and which of the two paths this Droplet took — never a password.

### Sign in and harden

The certificate is a real Let's Encrypt certificate for the IP address, so there is no browser warning.

**Passwords.** On a Droplet claimed in the browser, `.env` keeps `ADMIN_PASSWORD` blank on purpose — the password lives only in the database, and reboots and `start.sh --hosted` upgrades leave it alone. Change it in the app under **Settings → General → Password**. To reset a forgotten password on any Droplet, set `ADMIN_PASSWORD` in `/opt/trinity/.env` and re-run `./scripts/deploy/start.sh --hosted` (or `docker compose -f docker-compose.hosted.yml up -d backend`); the backend adopts the value on the next boot. A plain `restart` does not re-read `.env`.

Because the install recorded `do-marketplace` as its provenance, the first-run setup that opens on the Dashboard begins with a **Secure this instance** step for admins. It is a two-stage upgrade prompt, not a breakage warning:

1. **Give it a real name** — point a domain's A record at the Droplet, then save it as the **Public URL** on the step itself (the same field lives in **Settings → General**). Caddy on the Droplet obtains a Let's Encrypt certificate for that name the first time someone visits it — give DNS a moment to settle — so adding a domain is a Settings field and nothing else. Trinity then hands out the name instead of the IP. Saving a domain completes the step.
2. **Serve it without exposing it** — with that domain on Cloudflare, a Cloudflare Tunnel lets the server stop listening on the public internet while inbound integrations (Telegram, WhatsApp, VoIP, public agent links, webhook triggers) keep working. Set `TUNNEL_TOKEN` in `/opt/trinity/.env` and re-run `start.sh --hosted` — see [Public Access](public-access.md). This stage is guidance only and optional.

The step describes only what the instance *advertises* (the configured Public URL); nothing inspects a certificate or opens a socket. Skipping it is remembered per browser; re-open the sequence any time from **Settings → General → Re-run setup** or by adding `?onboarding=1` to the Dashboard URL. Provenance itself is recorded once at first boot and cannot be edited afterwards — the marker in `.env` is never re-read, and the API refuses to write or clear it — so the step never appears on an install that was not provisioned this way.

Connect a Claude credential, an OpenRouter key or a local model in the **Connect a model** step (the one required step; **Settings → General → Re-run setup** brings it back for any of the three. A Claude credential can also be added under **Settings → Integrations**; for OpenRouter or a local model, a key or address saved there does not finish setup, because the default runtime under **Settings → Agents** must also be OpenCode), then create your first agent — the two seeded agents (the Company Brain and a Chief of Staff) are created for you right after setup.

### Managing the Droplet

Over SSH or in the Droplet Console:

```bash
cd /opt/trinity

docker compose -f docker-compose.hosted.yml ps          # status
./scripts/deploy/stop.sh                                # stop (never `down`)
./scripts/deploy/start.sh --hosted                      # start
docker compose -f docker-compose.hosted.yml restart     # restart
docker compose -f docker-compose.hosted.yml logs -f backend
```

**Updating.** Pin the release you want in `.env`, check out the matching tag so the compose files and mounted config move with the images, and re-run the installer. Do both. `start.sh` reads `TRINITY_IMAGE_TAG` from the environment or `.env`, never from the checkout. A checkout alone leaves the old images running, and the run still reports success. The version in the web interface comes from the images, so check it to confirm the upgrade landed:

```bash
cd /opt/trinity
echo 'TRINITY_IMAGE_TAG=v1.1.0' >> .env
sudo git fetch --tags && sudo git checkout v1.1.0
sudo ./scripts/deploy/start.sh --hosted
```

**Backups.** Nightly and pre-migration database backups land in `/opt/trinity/trinity-data/backups/` (the data directory is `./trinity-data` relative to the checkout). They are on the same disk as the database, so they protect against corruption and mistakes, not against losing the Droplet — take Droplet snapshots as well. See [Backup and Restore](backup-and-restore.md).

**Support.** GitHub Issues on `abilityai/trinity`, label `do-marketplace`. DigitalOcean does not build or support Trinity.

## DigitalOcean installer script

`scripts/deploy/trinity-do-create.sh` gives you the 1-Click result from your own terminal. You create the admin account in the browser, as on the 1-Click, so open the address as soon as the script prints it. It needs [`doctl`](https://docs.digitalocean.com/reference/doctl/how-to/install/) installed and signed in (`doctl auth init` with a write-scoped API token). The step-by-step walkthrough — from installing `doctl` to adding a domain, with the installer's error messages and how to remove the Droplet — is [Deploy on DigitalOcean](digitalocean.md).

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/abilityai/trinity/<release-tag>/scripts/deploy/trinity-do-create.sh)
```

It asks for a **region** and a **Droplet name** (defaults offered), then for a confirmation that names the monthly cost.

It then creates an Ubuntu 24.04 Droplet (4 vCPU / 8 GB — Trinity's recommended size), attaches every SSH key already on your account, and hands the Droplet a first-boot script that clones the pinned release to `/opt/trinity`, runs `start.sh --provision --cloud digitalocean --hosted --unattended` (Docker, Caddy with the IP certificate, the firewall, then the install itself). The script polls `https://<ip>/` with certificate verification for up to fifteen minutes and prints the address when it answers. If it times out, open the Droplet's Console and read `/var/log/trinity-install.log`.

The installer does not ask for a Claude credential. When you first sign in, the setup that opens includes **Connect a model**, the one required step: paste a subscription token from `claude setup-token` or an Anthropic API key. It is checked with Anthropic before it is saved and handed to the seeded agents. An OpenRouter key or a local model also finishes the step; see [First-Time Setup](../../getting-started/setup.md#your-first-dashboard).

The install records `do-script` as its provenance, so the first-run **Secure this instance** step appears exactly as on the 1-Click. Day-two operations are identical — see [Managing the Droplet](#managing-the-droplet). The script pins the release it was fetched from; set `TRINITY_IMAGE_TAG` in the environment before running it to pick another.

## AWS

Three ways onto EC2 share the same installer (`start.sh --provision --cloud aws`): the [AWS Marketplace AMI](https://aws.amazon.com/marketplace/pp/prodview-q6f3biwa662o2) (subscribe, launch, nothing to install), a script install on your own Ubuntu 24.04 instance, and a CloudFormation stack. With no admin password supplied, the setup page asks for the instance's **EC2 instance ID** before it creates the admin, so someone who finds the IP cannot claim it. A timer follows a changed public IP after a stop/start. Step by step: [Deploy on AWS](aws.md).

## Vultr

The same provisioning runs on a Vultr instance (Ubuntu 24.04, 8 GB plan or larger, with a public IPv4). As root, on a fresh instance:

```bash
git clone --depth 1 --branch <release-tag> https://github.com/abilityai/trinity.git /opt/trinity
cd /opt/trinity
./scripts/deploy/start.sh --provision --cloud vultr --hosted --unattended
```

It reads the public IP from Vultr's metadata service, installs Docker, Caddy with the IP certificate and the host firewall, then installs Trinity. Use a release that includes Vultr support: v0.9.5 and earlier stop with `unsupported --cloud 'vultr'`. With no `ADMIN_PASSWORD` in the environment or `.env`, `--unattended` generates one and prints it in the final summary. The install records `script` as its provenance, which does not show the first-run **Secure this instance** step, so add a domain and a tunnel by following [Hardening a Marketplace Install](hardening.md) directly. Day-two commands are the ones in [Managing the Droplet](#managing-the-droplet), run from `/opt/trinity`.

A Vultr Marketplace app is prepared as an imageless listing: Vultr runs a first-boot script on a stock Ubuntu 24.04, which installs the latest stable release (about four minutes) and leaves the admin to be claimed in the browser, like the DigitalOcean 1-Click. The listing sets a minimum of 4 vCPUs and 8 GB RAM, so the deploy page does not offer smaller plans. The same script run as plain User Data on a smaller instance warns that it is below the 8 GB floor and installs anyway. Its install log is `/var/log/trinity-install.log`, and `/etc/trinity/ready` or `/etc/trinity/firstboot-failed` records the outcome.

## `.env` reference

Every key in `.env.example`, with the compose files that forward it. **A key a compose file does not forward does nothing on that install.** Legend: `dev` = `docker-compose.yml`, `prod` = `docker-compose.prod.yml`, `hosted` = `docker-compose.hosted.yml`. Keys marked "commented" ship commented out in `.env.example` and take effect only when you uncomment them.

### Core, security, admin

| Key | Forwarded by | What it does |
|---|---|---|
| `SECRET_KEY` | dev · prod · hosted | JWT signing key. Generated by `start.sh` if blank. |
| `CREDENTIAL_ENCRYPTION_KEY` | dev · prod · hosted | Encrypts credentials at rest. Generated if blank; never change once set. |
| `CREDENTIAL_ENCRYPTION_KEY_SECONDARY` | dev · prod · hosted | Decrypt-only fallback used only during key rotation (`scripts/deploy/rotate-credential-key.py`). Leave empty normally. |
| `INTERNAL_API_SECRET` | dev · prod · hosted | Scheduler-to-backend and internal-route secret. Generated if blank. |
| `AGENT_AUTH_SECRET` | dev · prod · hosted | Master for per-agent in-container auth tokens. Generated if blank; never rotate. |
| `ADMIN_USERNAME` | dev · prod · hosted | Admin account username (default `admin`). |
| `ADMIN_PASSWORD` | dev · prod · hosted | Admin password; also the MCP server's legacy password auth. Prod refuses to render if unset or blank; hosted refuses only unset (blank is the marketplace browser-claim path). |
| `ADMIN_PASSWORD_SOURCE` (commented) | hosted | `browser` marks a deliberately blank `ADMIN_PASSWORD` on a marketplace image: no admin is provisioned and the first visitor creates one at `/setup`. `instance-id` is the AWS variant: `/setup` also asks for the EC2 instance ID. Written by provisioning; leave unset on every other install (a blank password without it is refused). |
| `ANTHROPIC_API_KEY` | dev · prod · hosted | Platform-wide Claude API key for agents (or set it in Settings). |
| `PUBLIC_ACCESS_REQUESTS_ENABLED` | dev · prod · hosted | `true` lets anyone reaching the backend add their own email to the login whitelist (`POST /api/access/request`). Default `false`. |
| `ALLOW_PDF_UPLOADS` | dev · prod · hosted | `true` allows PDF attachments in web chat and external channels (default `false`). The file is delivered unchanged; reading it is up to the agent. |
| `DOCKER_GID` | dev · prod · hosted | Group of the Docker socket inside the backend container (default `999`; `start.sh` detects it). |

### Outbound intake and telemetry

| Key | Forwarded by | What it does |
|---|---|---|
| `OPERATOR_INTAKE_ENABLED` | dev · prod · hosted | `false` disables the once-per-install, opt-in operator contact submission. |
| `OPERATOR_INTAKE_URL` | dev · prod · hosted | Endpoint for that submission (override to self-host). |
| `DO_NOT_TRACK` | dev · prod · hosted | Any value other than `0`/empty/`false` is the one setting after which the instance makes no request to a vendor-operated host: it disables the operator intake, telemetry sharing, the help widget's reports and the docs Q&A service (the widget's Ask tab and the `ask_trinity` tool), and removes both vendor hosts from the Content-Security-Policy. Read at run time by the backend and MCP server, and on prod and hosted by the frontend's nginx, which serves the Content-Security-Policy; recreate those containers after changing it. Your own model provider, GitHub, email and channel settings are not affected. |
| `BUG_REPORTING_ENABLED` | dev · prod · hosted | `false` removes the help widget's Bug / Feature / Feedback tabs at run time, on the published images too. |
| `ASK_TRINITY_ENABLED` | dev · prod · hosted | `false` removes the help widget's Ask tab and stops the `ask_trinity` MCP tool from being registered. With this and `BUG_REPORTING_ENABLED` both off, the help widget is not shown. |
| `TELEMETRY_SHARING_ENABLED` | dev · prod · hosted | Hard kill switch for opt-in usage sharing (`false` → the Settings consent toggle refuses). |
| `TELEMETRY_SHARING_URL` | dev · prod · hosted | Receiver endpoint (override to self-host). |
| `TELEMETRY_SHARING_INTERVAL_HOURS` | dev · prod · hosted | Sharing heartbeat cadence (default 24). |
| `TELEMETRY_SHARING_BACKFILL_DEFAULT_DAYS` | dev · prod · hosted | Default backfill window at consent (default 30). |
| `TEMPLATE_REGISTRY_ENABLED` | dev · prod · hosted | `false` stops fetching the vendor template registry (air-gap). |
| `TEMPLATE_REGISTRY_URL` | dev · prod · hosted | Registry document URL (HTTPS only, no redirects). |
| `VITE_BUG_REPORTING_ENABLED` | prod build only | Baked into the production frontend image at build time; `false` removes the in-app report tabs from a frontend built on this machine. It cannot change a published image: use the run-time `BUG_REPORTING_ENABLED` for that. |
| `VITE_BUG_INTAKE_URL` | prod build only | Bug-report endpoint baked into the production frontend (repointing also needs a CSP change in the frontend sources). |

### Email login

| Key | Forwarded by | What it does |
|---|---|---|
| `EMAIL_PROVIDER` | dev · prod · hosted | `console`, `smtp`, `sendgrid`, or `resend` (compose default `resend` when absent). |
| `EMAIL_CONSOLE_LOG_BODY` (commented) | dev | Development machines only: with `EMAIL_PROVIDER=console`, also print the mail body to the backend log, so a sign-in code can be read there. Off by default; the production and hosted compose files do not forward it. |
| `RESEND_API_KEY` | dev · prod · hosted | Resend API key. |
| `SENDGRID_API_KEY` | dev · prod · hosted | SendGrid API key. |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASSWORD` | dev · prod · hosted | SMTP transport. |
| `SMTP_FROM` | dev · prod · hosted | From address for verification emails. |
| `VERIFICATION_EMAIL_MAX_PER_MINUTE` | dev · prod · hosted | Most sign-in code emails the instance sends per minute, across every sign-in path (default 60). Over it, codes are not emailed and a warning is logged. |
| `EXTRA_CORS_ORIGINS` | dev · prod · hosted | Extra allowed browser origins, comma-separated. |

### OAuth providers and GitHub

| Key | Forwarded by | What it does |
|---|---|---|
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | dev · prod · hosted | Google Workspace OAuth. |
| `SLACK_CLIENT_ID` / `SLACK_CLIENT_SECRET` | prod · hosted | Slack OAuth app. |
| `SLACK_SIGNING_SECRET` | dev · prod · hosted | Verifies Slack webhook requests. |
| `SLACK_SOCKET_CONNECTION_COUNT` | dev · prod · hosted | Concurrent Slack Socket Mode connections (1–10, default 2). |
| `TELEGRAM_GROUP_CONTEXT_MAX_MESSAGES` / `TELEGRAM_GROUP_CONTEXT_MAX_AGE_HOURS` | dev · prod · hosted | How much recent group conversation a tagged Telegram turn carries (defaults 40 messages, 24 hours). |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | prod · hosted | GitHub OAuth app. |
| `GITHUB_PAT` | dev · prod · hosted | Platform PAT for cloning private template repos. |
| `TRINITY_GIT_BASE_URL` / `TRINITY_GIT_API_BASE` (commented) | gitea overlay only | Self-hosted git (GitHub Enterprise, Gitea); active only under `-f docker-compose.gitea.yml`. |
| `NOTION_CLIENT_ID` / `NOTION_CLIENT_SECRET` | prod · hosted | Notion OAuth app. |

### Models, image generation, voice, telephony

| Key | Forwarded by | What it does |
|---|---|---|
| `GEMINI_API_KEY` | dev · prod · hosted | Platform image generation; also required for voice and VoIP. |
| `GOOGLE_API_KEY` | dev · prod · hosted | Injected into Gemini-runtime agents; platform fallback for `GEMINI_API_KEY`. |
| `OPENROUTER_API_KEY` | dev · prod · hosted | Fallback OpenRouter key for agents on the OpenCode runtime (`openrouter/<model>`). A key saved through the settings API wins. Empty = not configured. See [Agent Runtimes → OpenCode agents](../../agents/agent-runtimes.md#opencode-agents). |
| `OPENCODE_DEFAULT_PROVIDER_BASE_URL` | dev · prod · hosted | Fallback root URL of the default (Ollama) provider for OpenCode agents, for example `http://your-host:11434`; the agent appends `/v1`. A saved setting wins. Empty = not configured. |
| `ELEVENLABS_API_KEY` | dev · prod · hosted | Outbound voice replies on channels; empty = off. |
| `ELEVENLABS_MODEL_ID` | dev · prod · hosted | ElevenLabs model (default `eleven_multilingual_v2`). |
| `TTS_MAX_CHARS` | dev · prod · hosted | Replies longer than this are delivered as text instead of synthesized. |
| `GEMINI_TEXT_MODEL` / `GEMINI_TRANSCRIPTION_MODEL` / `GEMINI_IMAGE_MODEL` (commented) | dev · prod · hosted | Override the built-in Gemini model ids. Keep commented unless overriding — an empty value shadows the default. The image model defaults to `gemini-nano-banana-2.1`; set `GEMINI_IMAGE_MODEL` if your Google account does not have that model. |
| `DIRECT_VOICE_ENABLED` (commented) | dev · prod · hosted | Workspace [Direct calls](../../advanced/voice-chat.md#direct-calls); on when a speech key exists. A value saved in Settings wins. |
| `GEMINI_STT_MODEL` / `GEMINI_TTS_MODELS` (commented) | dev · prod · hosted | Speech-to-text model and comma-separated text-to-speech models for Direct calls. Keep commented unless overriding. |
| `VOICE_ENABLED` | dev · prod · hosted | Voice chat platform-wide (default on). |
| `VOICE_MODEL` (commented) | dev · prod · hosted | Gemini Live model override. Keep commented unless overriding. |
| `WORKSPACE_VOICE_MAX_DURATION` | dev · prod · hosted | Max length of one Workspace voice call, seconds (default 1800). |
| `VOIP_ENABLED` | dev · prod · hosted | Outbound phone calls via Twilio (default off; also needs a per-agent binding). |
| `A2A_OUTBOUND_ENABLED` | dev · prod · hosted | Let agents task external A2A agents (default off; also needs registered endpoints). |
| `AAUTH_ENABLED` (commented) | dev · prod · hosted | Seed for the AAuth switch — agents sign their calls to other Trinity instances and verified callers are accepted. Ships unset so the **Settings › Integrations** switch stays authoritative; a value saved there wins over this variable. Needs `AAUTH_ISSUER` to take effect. See [A2A Protocol → AAuth](../../integrations/a2a-protocol.md#aauth-agent-identity--trinity-to-trinity-without-a-shared-key). |
| `AAUTH_ISSUER` | dev · prod · hosted | This instance's AAuth identity domain: `https://<host>`, lowercase, no port, no path. Must match the host in the Agent Card URLs. Editable in Settings; a saved value wins. |
| `AAUTH_PROTOTYPE_ENABLED` | dev · prod · hosted | The person-token and resource-calling prototypes (default `false`; inert without `AAUTH_ENABLED`). |
| `AAUTH_PERSON_SERVER` | dev · prod · hosted | Prototype: the person server agents bind through, `https://<host>`. Unset → person-token requests fail closed. |
| `AAUTH_RESOURCE_ALLOWLIST` | dev · prod · hosted | Prototype: the AAuth resources agents may call, as a comma-separated list or JSON array of `https://<host>` origins. Empty or malformed → **no** resource is callable (fail closed). |
| `VOIP_MAX_CALL_DURATION` / `VOIP_DEFAULT_DAILY_CALL_CAP` / `VOIP_CALL_RATE_LIMIT` / `VOIP_CALL_RATE_WINDOW` / `VOIP_TICKET_TTL_SECONDS` / `VOIP_INTENT_TTL_SECONDS` | dev · prod · hosted | Telephony spend and abuse controls. |

### Rate limits and caps

| Key | Forwarded by | What it does |
|---|---|---|
| `REPORT_RATE_LIMIT` | dev · prod · hosted | Structured reports an agent may create per 60 s. |
| `METRICS_RATE_LIMIT` / `METRICS_READ_RATE_LIMIT` / `OBJECTIVES_READ_RATE_LIMIT` | dev · prod · hosted | Per-agent metric writes, metric reads and objective reads per 60 s. |
| `METRICS_RETENTION_DAYS` / `METRICS_DAILY_POINT_CAP` (commented) | dev · prod · hosted | Metric point retention (default 365 days) and per-agent daily cap (default 100,000). Fallbacks: a value saved in **Settings → Retention** wins. Setting one here pins it and makes that row read-only. |
| `INTER_AGENT_MAX_CHAIN_DEPTH` (commented) | dev · prod · hosted | Agent-to-agent hops one call chain may take (1–32, default 8). A fallback, like the metric knobs. |
| `CALLER_WAKE_MAX_PER_HOUR` (commented) | dev · prod · hosted | How many times per hour one agent's ended runs may wake the agent that delegated them (default 120; `0` = unlimited). A fallback, like the metric knobs. |
| `SCRIPT_RUNNER_POOL_SIZE` (commented) | dev · prod · hosted | How many [script playbooks](../../automation/skills-and-playbooks.md) run at once across the fleet (1–64, default 8). Applies after a backend restart. |
| `CANVAS_MAX_PER_AGENT` | dev · prod · hosted | Canvases an agent may hold before writes are refused (default 100). |
| `PORTAL_CHAT_BURST_LIMIT` / `PORTAL_CHAT_HOURLY_LIMIT` | dev · prod · hosted | Workspace chat sends per (email, agent). |
| `PORTAL_UPLOAD_BURST_LIMIT` / `PORTAL_UPLOAD_HOURLY_LIMIT` | dev · prod · hosted | Workspace uploads per email. |
| `PORTAL_FILE_BURST_LIMIT` / `PORTAL_FILE_HOURLY_LIMIT` / `PORTAL_FILE_DELETE_BURST_LIMIT` | dev · prod · hosted | Workspace file downloads and deletes per email. |
| `PORTAL_TITLE_MODEL` / `PORTAL_TITLE_TIMEOUT_SECONDS` | dev · prod · hosted | Model and timeout used to name a Workspace thread. |
| `SKILLS_RECONCILE_MAX_REMOVALS` / `SKILLS_FLEET_INJECT_CONCURRENCY` | dev · prod · hosted | Skills-library reconcile safety cap and fleet re-inject parallelism. |
| `TRINITY_DEFAULT_SKILL_SOURCE` / `TRINITY_DEFAULT_SKILL_SOURCE_REF` (commented) | dev · prod · hosted | Bundled community skills source seeded on fresh installs; set the URL to `""` to disable the seed. |
| `WEBHOOK_RATE_LIMIT` / `WEBHOOK_IP_RATE_LIMIT` / `WEBHOOK_MAX_BODY_BYTES` | dev · prod · hosted | Public webhook trigger limits. |
| `REMINDER_MESSAGE_MAX_CHARS` / `REMINDER_MIN_DELAY_SECONDS` / `REMINDER_MAX_DELAY_SECONDS` / `MAX_PENDING_REMINDERS_PER_AGENT` / `MAX_REMINDERS_PER_AGENT_PER_DAY` / `REMINDER_RATE_LIMIT` | dev · prod · hosted | Agent self-reminder caps. |
| `OPERATOR_QUEUE_MAX_PENDING_PER_AGENT` / `OPERATOR_QUEUE_CREATE_RATE_LIMIT` / `OPERATOR_QUEUE_CREATE_RATE_WINDOW` / `OPERATOR_QUEUE_FLEET_CREATE_RATE_LIMIT` / `OPERATOR_QUEUE_MAX_SCAN_PER_CYCLE` / `OPERATOR_QUEUE_MAX_FILE_BYTES` / `OPERATOR_QUEUE_TITLE_MAX` / `OPERATOR_QUEUE_QUESTION_MAX` / `OPERATOR_QUEUE_CONTEXT_MAX_BYTES` / `OPERATOR_QUEUE_OPTIONS_MAX_BYTES` / `OPERATOR_QUEUE_MAX_OPTIONS` / `OPERATOR_QUEUE_OPTION_MAX_CHARS` / `OPERATOR_QUEUE_ASK_TITLE_MAX_CHARS` / `OPERATOR_QUEUE_PROPOSAL_MAX_BYTES` / `OPERATOR_QUEUE_ID_MAX` / `OPERATOR_QUEUE_EXECUTION_ID_MAX` / `OPERATOR_QUEUE_EMAIL_MAX` / `OPERATOR_QUEUE_FLOOD_ALERT_COOLDOWN_SECONDS` / `OPERATOR_ALERT_MAX_PENDING_PER_TYPE` | dev · prod · hosted | Operator-queue ingestion caps (bound a runaway agent). |
| `OPERATOR_PLATFORM_ALERT_LIFETIME_DAYS` / `OPERATOR_PLATFORM_ALERT_SNOOZE_DAYS` | dev · prod · hosted | A platform alert expires this many days after its last reading (default 14); once a person ends one, the same reading files nothing for this many days unless its priority rises (default 7). |
| `NEVERMINED_MAX_INFLIGHT` / `NEVERMINED_FACILITATOR_WAIT_SECONDS` | dev · prod · hosted | Fleet-wide ceiling on concurrent payment verify/settle calls (default 8) and how long a call waits for a slot before answering "busy, retry" (default 5 s). |
| `NEVERMINED_DELEGATION_MAX_INFLIGHT` | dev · prod · hosted | Fleet-wide ceiling on concurrent payment-delegation checks and revocations (default 4). |

### Install identity, URLs, ports, data

| Key | Forwarded by | What it does |
|---|---|---|
| `TRINITY_INSTALL_SOURCE` | dev · prod · hosted | Install-provenance marker (`do-marketplace`, `vultr-marketplace`, `aws-marketplace`, `do-script`, `aws-script`, `script`); written by `start.sh --provision`, read once at first boot and recorded permanently. Leave empty on an ordinary install. |
| `BACKEND_URL` | dev · prod · hosted | Backend base URL used to build OAuth callback URLs (default `http://localhost:8000`). |
| `FRONTEND_PORT` | dev · prod · hosted | Host port for the web UI (default 80). |
| `TRINITY_CLIENT_HEADER_BUFFER_SIZE` | prod · hosted | Request-header buffer size of the frontend nginx: `8k`, `16k`, `32k` or `64k` (default `32k`, four buffers each). The default fits the large session cookies of a sign-in proxy placed in front of Trinity; with a smaller buffer such a request answers `400 Request Header Or Cookie Too Large`. **Any other value stops the frontend container at start**, with a log line naming the four accepted values. |
| `FRONTEND_URL` | dev · prod · hosted | Public UI URL for email links and OAuth callbacks. |
| `PUBLIC_CHAT_URL` | dev · prod · hosted | External base URL for public chat links, the A2A agent card and paid-agent URLs (the **Public URL** setting overrides it). |
| `TRINITY_IMAGE_TAG` | hosted | Which published image set to pull (default `latest`). Ignored by source builds. |
| `TUNNEL_TOKEN` | prod · hosted | Cloudflare Tunnel token; the `cloudflared` service is profile-gated. |
| `FRONTEND_BIND_ADDRESS` | prod · hosted | Host interface the web UI is published on. Empty = every interface. `start.sh --provision` sets `127.0.0.1`, so only Caddy reaches it. |
| `CADDY_PROXY_PORT` | prod · hosted | Loopback port a Caddy on the same host uses to pass visitors' addresses through (default `18082`). Change it only if something else holds the port. |
| `TRUSTED_PROXIES` | prod · hosted | Your own reverse proxies or load balancers on other hosts, as addresses or CIDRs, comma-separated. Trinity then attributes their requests to the client named in `X-Forwarded-For`, so make sure each one overwrites or appends that header. Empty by default. Wildcards, loopback and the platform's own Docker networks are refused at startup. |
| `TRINITY_PROXY_PREFIX` | prod · hosted | First three octets of the ingress network's `/24` (default `172.30.0`). Change it only if that range is already used on the host. |
| `TRINITY_TAILNET_SWITCH` | none — read by `start.sh --provision` | `1` lets the private-access panel move the instance onto its owner's own Tailscale tailnet. Needs Tailscale installed. |
| `PRIVATE_NETWORK_CIDRS` | none — read by `start.sh --provision` | Source ranges served over plain HTTP by the Caddy that provisioning installs (a VPN-only instance). Empty = every HTTP request redirects to HTTPS. Apply a change with `--caddy-only` — see [Hardening](hardening.md#reaching-the-ui-over-the-tailnet). |
| `SSH_HOST` | dev · prod · hosted | Host advertised for agent SSH access (auto-detected from `FRONTEND_URL` when empty). |
| `AGENT_SSH_BIND_ADDRESS` | dev · prod · hosted | Host interface each agent's SSH port (2222–2262) is published on. Unset or blank means `127.0.0.1`: reachable from the host only, or through it with `ssh -J`. A VPN interface IP (set `SSH_HOST` to the same address) or `0.0.0.0` (pair it with `scripts/deploy/docker-firewall.sh`) widens it. Must be an IP literal; anything else falls back to loopback and logs an error. Read when an agent is created or recreated, so an existing agent keeps its binding until it is recreated. See [Hardening](hardening.md). |
| `TRINITY_DATA_PATH` | prod · hosted | Bind-mount directory for `/data` (default `./trinity-data`). Dev uses a named volume. |
| `HOST_TEMPLATES_PATH` | prod · hosted | Host path of the agent-template directory when compose runs outside the repo root. Dev always uses `config/agent-templates` in the checkout. |
| `TRINITY_INSTANCE_NAME` | dev · prod · hosted | Label naming this instance in outbound alerts. |
| `TRINITY_DEFAULT_SYSTEM_MANIFEST` | dev · prod · hosted | Which system manifest a fresh install deploys once, on top of the two seeded agents. Empty (the default) or `disabled`: none. `bundled`: the bundled three-agent example fleet. A path: your own manifest. An empty value used to deploy the bundled fleet. See [System Manifests → Default System on First Run](../../collaboration/system-manifest.md#default-system-on-first-run). |
| `TRINITY_MANIFESTS_DIR` | dev · prod · hosted | Directory the "Install a system" catalog reads (bind-mount it too). |

### Redis

| Key | Forwarded by | What it does |
|---|---|---|
| `REDIS_PASSWORD` | dev · prod · hosted (also the sibling test stack) | Redis admin (`default`) user password. |
| `REDIS_BACKEND_PASSWORD` | dev · prod · hosted (also the sibling test stack) | Runtime password for the `backend`/`scheduler` users; compose builds `REDIS_URL` from it. |

### Database

| Key | Forwarded by | What it does |
|---|---|---|
| `DATABASE_URL` (commented) | dev · prod · hosted | Unset = the bundled PostgreSQL. `postgresql://…` = that server. Empty = SQLite, refused (see [Database backend](#database-backend)). Keep the line commented: `start.sh` reads an uncommented one, even empty, as a choice already made. |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` (commented) | dev · prod · hosted | PostgreSQL connection pool (defaults 10 / 20). |
| `POSTGRES_PASSWORD` | dev · prod · hosted | Required; the files do not render without it. `start.sh` generates it. `POSTGRES_DB` and `POSTGRES_USER` are dev only; prod and hosted fix both at `trinity`. |
| `TRINITY_POSTGRES_VOLUME` (commented) | prod · hosted | Reuses an existing data volume with no copy. |

### Logs, backups, retention

| Key | Forwarded by | What it does |
|---|---|---|
| `LOG_RETENTION_DAYS` | dev · prod · hosted | Days of raw Vector logs kept before archival/deletion (default 5). |
| `LOG_ARCHIVE_ENABLED` | dev · prod · hosted | Compress logs to `/data/archives` instead of deleting (default true). |
| `LOG_CLEANUP_HOUR` | dev · prod · hosted | UTC hour of the daily log cleanup (default 3). |
| `DB_BACKUP_ENABLED` | dev · prod · hosted | `false` disables the nightly backup and the boot pre-migration copy. |
| `DB_BACKUP_HOUR` / `DB_BACKUP_MINUTE` | dev · prod · hosted | Nightly backup time, UTC (default 03:30). |
| `DB_BACKUP_PG_DUMP_TIMEOUT_SECONDS` | dev · prod · hosted | Wall-clock budget for `pg_dump` (default 1800). |
| `CONTAINER_LOG_MAX_SIZE` / `CONTAINER_LOG_MAX_FILE` | dev · prod · hosted | Docker log rotation for platform services (default `10m` × 3). |
| `AGENT_LOG_MAX_SIZE` / `AGENT_LOG_MAX_FILE` | dev · prod · hosted | Docker log rotation for agent containers (applied on recreate). |
| `AGENT_TMP_SIZE` | dev · prod · hosted | Size of each agent's RAM-backed `/tmp` (default `512m`; applied on recreate). |
| `AGENT_IDLE_FINALIZE_S` | dev · prod · hosted | Seconds of stdout silence before a headless turn may finalize early (default 300; applied on recreate). |

### MCP server

| Key | Forwarded by | What it does |
|---|---|---|
| `MCP_BIND_ADDRESS` | dev · prod · hosted | Host interface the MCP server's port 8080 is published on. `.env.example` ships `127.0.0.1`; empty = every interface. Clients elsewhere use the web UI's `/mcp`. |
| `MCP_EXTERNAL_ACCESS` (commented) | dev · prod · hosted | `true` admits MCP clients outside the server while no choice is saved in **Settings → MCP Keys**; a saved choice wins. See [External MCP access](../../integrations/mcp-server.md#external-mcp-access). |
| `MCP_REPORT_BACK_ENABLED` | dev · prod · hosted | `false` stops delegated runs from posting their outcome back into the conversation that asked for them (default on). |
| `MCP_AGENT_CHAT_PULL_ENABLED` | dev · prod · hosted | Experimental: route agent-to-agent chat through the async task path. |
| `MCP_INLINE_AUTH_ENABLED` | dev · prod · hosted | Keyless email-code sign-in over MCP (default off; expose the MCP port over TLS only when on). |
| `MCP_INLINE_AUTH_TIMEOUT_MS` | dev · prod · hosted | Relay timeout for the inline-auth path. |
| `MCP_CHAT_TIMEOUT_MS` / `MCP_RECOVERY_TIMEOUT_MS` | dev · prod · hosted | Sync-chat ceiling and the post-abort execution lookup budget. |
| `MCP_A2A_TIMEOUT_MS` | dev · prod · hosted | Outbound A2A fetch timeout. |
| `ASK_TRINITY_ENDPOINT` (commented) | dev · prod · hosted | Endpoint behind the `ask_trinity` docs-Q&A tool. |

### Execution, dispatch, reliability

| Key | Forwarded by | What it does |
|---|---|---|
| `BACKEND_WORKERS` (commented) | prod · hosted | Number of backend worker processes (default 2). Dev always runs one, with reload. Every background loop starts in each worker and each worker holds its own database pool, so keep `BACKEND_WORKERS` × (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`), plus the scheduler, under PostgreSQL's `max_connections`. |
| `PULL_MODE_PILOT_AGENTS` / `MAX_REDELIVERY` | dev · prod · hosted | Pull-mode pilot agents (empty = off) and the poison-task redelivery cap. |
| `DISPATCH_ASYNC` | dev · prod · hosted | Fire-and-forget dispatch of schedule/webhook turns (default false). |
| `BACKEND_AGENT_CALL_LIMIT` / `BACKEND_AGENT_CALL_QUEUE_TIMEOUT_S` | dev · prod · hosted | Concurrent outbound agent calls per backend worker and the queue wait ceiling. |
| `DISPATCH_BREAKER_ENABLED` | dev · prod · hosted | Global gate for the per-agent dispatch circuit breaker (default false). |
| `SUBSCRIPTION_SWEEP_CONCURRENCY` | dev · prod · hosted | Parallel probes in the subscription-headroom sweep. |
| `REDELIVERY_GOVERNOR_ENABLED` / `REDELIVERY_FLEET_LIMIT` / `REDELIVERY_FLEET_WINDOW_SECONDS` / `REDELIVERY_AGENT_LIMIT` / `REDELIVERY_AGENT_WINDOW_SECONDS` / `CORRELATED_FAILURE_THRESHOLD` / `CORRELATED_FAILURE_WINDOW_SECONDS` / `CORRELATED_PAUSE_TTL_SECONDS` / `REDELIVERY_PAUSE_RETRY_AFTER_SECONDS` | dev · prod · hosted | Re-delivery governor (default off) and its caps. |

### Memory search

| Key | Forwarded by | What it does |
|---|---|---|
| `TRINITY_MEMORY_EMBEDDING_MODEL` / `FASTEMBED_CACHE_PATH` (commented) | none — set inside the backend image | Leave both unset unless you build your own backend image. |

### Observability

| Key | Forwarded by | What it does |
|---|---|---|
| `EVENT_LOOP_PROBE_ENABLED` / `EVENT_LOOP_STALL_THRESHOLD_MS` / `LOOP_TICK_WARN_MS` (commented) | dev · prod · hosted | The backend's event-loop probe (default on). It writes a `[LoopHealth]` warning to the backend log when something blocked a worker's event loop for longer than the stall threshold (default 150 ms), naming the process and the code location, and when a background cycle took longer than the tick threshold (default 250 ms). Turn it off with `false`. |
| `OTEL_ENABLED` | dev · prod · hosted | Claude Code metrics export from agents (default 1). |
| `OTEL_COLLECTOR_ENDPOINT` | dev · prod · hosted | Collector endpoint (default the bundled `trinity-otel-collector`). |
| `OTEL_METRICS_EXPORTER` / `OTEL_LOGS_EXPORTER` / `OTEL_EXPORTER_OTLP_PROTOCOL` / `OTEL_METRIC_EXPORT_INTERVAL` | dev · prod · hosted | Exporter settings. |
| `TELEMETRY_CONTAINER_STATS_TTL` / `TELEMETRY_DOCKER_POOL_SIZE` | dev · prod · hosted | Container-stats cache freshness and Docker fetch parallelism. |
| `CANARY_ENABLED` / `CANARY_SLACK_WEBHOOK_URL` | dev · prod · hosted | Continuous invariant watcher (staging/dev) and its Slack webhook. `1`, `true`, `yes` or `on` (any case) turns the watcher on; unset, `0`, `false`, `no` or `off` leaves it off. Any other value also leaves it off and logs a warning at startup naming the value. |
| `SYNC_HEALTH_POLL_INTERVAL_SECONDS` | dev · prod · hosted | Seconds between git sync-health polls of each git-enabled agent (default 60). Each poll runs a `git fetch` inside the agent, so raise it to cut that load on a large fleet. An invalid or non-positive value falls back to 60. |

## See Also

- [Public Access](public-access.md) — Cloudflare Tunnel for webhooks, public chat and `/mcp`
- [Upgrading](upgrading.md) — How to update Trinity safely, source and hosted
- [Backup and Restore](backup-and-restore.md) — Protecting your database
- [Monitoring](monitoring.md) — Health checks and recovery patterns
- [Ops Agent](ops-agent.md) — Automated day-to-day operations
- [First-Time Setup](../../getting-started/setup.md) — What a fresh install contains
