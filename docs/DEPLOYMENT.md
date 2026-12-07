# Trinity Local Development Guide

This guide covers setting up Trinity for local development.

> **Deploying to a server?** Use the [trinity-ops-public](https://github.com/abilityai/trinity-ops-public) ops agent — a Claude Code agent that manages any Trinity instance (health checks, updates, rollback, log triage, provisioning guides for Hetzner / GCP / AWS / DigitalOcean).

## Prerequisites

- Docker and Docker Compose v2+
- 8 GB RAM minimum (recommended: 16 GB for multiple agents)

## Quick Start

```bash
# 1. Clone the repository
git clone https://github.com/abilityai/trinity.git
cd trinity

# 2. Copy and configure environment
cp .env.example .env
# Edit .env with your settings (see Configuration section)

# 3. Build the base agent image
./scripts/deploy/build-base-image.sh

# 4. Start all services
./scripts/deploy/start.sh

# 5. Access the platform
# Web UI: http://localhost
# API Docs: http://localhost:8000/docs
```

## Which compose files go together (#2528)

Trinity ships **three complete stacks**, not one base file plus overlays.
`docker-compose.prod.yml` and `docker-compose.hosted.yml` are standalone: each
restates the hardening (`security_opt`, `group_add`, `cap_drop`) because nothing
else supplies it. The supported file sets are exactly these, and CI renders every
one of them (`container-security.yml` → `verify-compose-file-sets`):

| Install | Command | Where `/data` lives |
|---|---|---|
| Dev (source build, localhost) | `./scripts/deploy/start.sh` — i.e. `docker compose up -d` (auto-merges `docker-compose.override.yml` if present) | named volume `trinity-data` |
| Production (source build) | `docker compose -f docker-compose.prod.yml up -d` (+ `-f docker-compose.prod.enterprise.yml` with the enterprise submodule) | bind mount `${TRINITY_DATA_PATH:-./trinity-data}` |
| Hosted (prebuilt GHCR images) | `./scripts/deploy/start.sh --hosted` — day-two: `docker compose -f docker-compose.hosted.yml …` | bind mount `${TRINITY_DATA_PATH:-./trinity-data}` |

**Updating any of these: `./scripts/deploy/update.sh`** (#3007). It reads which
file set the host runs from the running backend's compose labels — including the
enterprise overlay — so an update never recreates the backend from the wrong set.
`--check` previews it and changes nothing; see
[Upgrading](user-docs/guides/deploying/upgrading.md).

**Never stack the dev file under prod or hosted** (`-f docker-compose.yml -f
docker-compose.prod.yml`). Compose merges list-type keys by concatenation, so the
combination either fails validation on the duplicated hardening entries (Compose
≥ 2.24) or, on older versions, silently gives the frontend two host mappings for
one port and it never joins its network. The "duplicates" are not the bug — the
stack is.

**Never run a bare `docker compose up -d` on a production host.** It loads the
dev file, whose `/data` is the named volume, and boots a healthy-looking backend
on an empty database while the real one sits untouched in `TRINITY_DATA_PATH`.
`start.sh` refuses this crossing and names the file set the host was installed
with; `quickstart.sh` is now an alias for `start.sh`, so it inherits the refusal.
If both stores already exist (the state a wrong-file start leaves behind),
`start.sh` warns which one it is about to use rather than staying silent.

## Installing on a server — use the pull-only path (#2280)

**On a server, `--hosted` is the default you want.** The Quick Start above builds
every image from source, and the agent base image alone (Python + Node + Go +
Claude Code, ~1.9 GB) takes 5-10 minutes and wants more RAM than a small VM has
spare. Hosted mode pulls prebuilt images from GHCR instead, so a fresh VM is
serving in roughly two minutes:

```bash
git clone https://github.com/abilityai/trinity.git && cd trinity
cp .env.example .env          # set ADMIN_PASSWORD, ANTHROPIC_API_KEY, ...

# Pin the release you want, in .env — `latest` moves on every Trinity release,
# so an unpinned install turns your next upgrade into an unscheduled one.
# Each release publishes v0.9.0, 0.9.0, 0.9, latest and sha-<short> for the
# same digest, so either version spelling works.
echo 'TRINITY_IMAGE_TAG=v0.9.0' >> .env

./scripts/deploy/start.sh --hosted --unattended
```

`start.sh` reads `TRINITY_IMAGE_TAG` from `.env` (an explicit shell or CI value
wins over it). Put it in the file rather than the environment: `.env` is where
the pin survives a reboot, an unattended re-run, and whoever runs the upgrade
next.

This is the same script, the same `.env` contract and the same
`ADMIN_PASSWORD` behaviour as a source install — only the image source differs.
`--hosted` selects [`docker-compose.hosted.yml`](../docker-compose.hosted.yml),
which is `docker-compose.prod.yml` with the `build:` blocks replaced by GHCR
`image:` references and nothing else changed (a CI guard,
`tests/unit/test_2280_hosted_compose_parity.py`, fails the build if the two ever
disagree on a service, port, volume, network or environment variable).

If a pull fails with `denied` or `unauthorized` rather than `manifest unknown`,
the tag exists but its GHCR package is not public. That is a publishing fault,
not a local one — the release workflow verifies anonymous pullability for every
image it pushes (`Verify anonymous pull` in
[`publish-images.yml`](../.github/workflows/publish-images.yml)), so a red step
there is the signal; report it rather than working around it with a login.

**Minimum size: 8 GB RAM.** Below that the agent containers and the platform
services contend and turns start failing under load.

**Converting an existing source install in place is not a drop-in.** The dev
stack keeps `/data` in the named volume `trinity-data`; hosted (like prod) binds
`${TRINITY_DATA_PATH:-./trinity-data}`. They are different stores, so `--hosted`
in a checkout that has been running `docker-compose.yml` would come up on an
empty database and migrate from zero while the real one sat in the volume —
with Redis, which the two stacks share, not reset. `start.sh --hosted` detects
this and refuses with the copy command rather than starting; run that, then
re-run.

**Run `start.sh --hosted` to upgrade, not a bare `docker compose pull`.** The
agent base image is not a compose service — the backend creates agent containers
through the Docker SDK from the local tag `trinity-agent-base:latest` — so the
script pulls it and retags it separately. A plain `docker compose -f
docker-compose.hosted.yml pull` updates the four platform images and silently
leaves every agent on the old runtime.

Useful commands on a hosted install (note the explicit `-f` — hosted opts out of
compose's default file merge):

```bash
docker compose -f docker-compose.hosted.yml logs -f backend
docker compose -f docker-compose.hosted.yml stop     # 'stop', never 'down'
```

### The shape you are building toward

![Trinity deployment topology — one host, VPN-private access, tunnel-published public endpoints, agents isolated from the data plane](assets/trinity-deployment-topology.webp)

One host runs everything as Docker containers on two isolated bridge networks —
agents have no route to Redis or the platform database. Operators reach the full
UI + API over your VPN (Tailscale recommended); public users and channel
webhooks reach only the routes you publish through an outbound tunnel, so the
host opens no inbound ports. The table below is how you pick that public edge.

### TLS on a bare VM

Trinity serves plain HTTP and terminates TLS **outside** the application. There
is no HTTPS listener in the compose file and no auto-certificate step, so pick
one of these before putting an instance on a public address:

| Path | What it gives you | When to use it |
|---|---|---|
| **Tunnel** (Cloudflare Tunnel — set `TUNNEL_TOKEN` in `.env`) | HTTPS at a real hostname, no inbound ports open at all | The default for a public instance. Nothing to renew. |
| **Private network** (Tailscale / WireGuard / VPC) | Encrypted transport, instance not on the public internet | What the managed fleet runs. HTTP over a WireGuard tunnel is encrypted — this is a finished posture, not a compromise. On a provisioned host, set `PRIVATE_NETWORK_CIDRS` so the web server serves those sources rather than redirecting them to an HTTPS address a private IP can never hold. Inbound channels (Telegram, WhatsApp, VoIP, public links, webhooks) need a public URL and stop working — pair with a tunnel if you use them. |
| **Reverse proxy you run** (Caddy / nginx + Let's Encrypt) | HTTPS at your own domain | You already operate a proxy, or you need a domain the tunnel can't serve. |

Plain HTTP on a public IPv4 with none of the above is the one combination to
avoid: credentials and JWTs cross the network in the clear.

### Firewall: Docker publishes past ufw

A host firewall does not cover ports Docker publishes. Docker inserts its own
iptables rules ahead of ufw's `INPUT` chain, so `ufw default deny incoming`
with `22`, `80` and `443` allowed still leaves every published container port
— the backend's 8000, the MCP server's 8080 and each agent's SSH
port in 2222–2262 — answering on the public interface. The hook Docker honours
is the `DOCKER-USER` chain.

On a hand-installed VM (anything that did not run `start.sh --provision`) do
one of these:

1. **Run the firewall script Trinity ships** (recommended; it is what
   `--provision` installs):

   ```bash
   sudo ./scripts/deploy/docker-firewall.sh
   ```

   It fills `DOCKER-USER` with a `TRINITY-FW` chain that lets established
   traffic and the Docker bridges through and drops everything else arriving at
   a container from outside, with no per-port list to keep in step with the
   compose files. Re-run it after a Docker reinstall.

2. **Or keep the exposure off the interface in the first place.** Agent SSH
   ports are published on `127.0.0.1` unless you set `AGENT_SSH_BIND_ADDRESS`
   in `.env` (a VPN interface IP, or `0.0.0.0` for every interface); the MCP
   server's 8080 follows `MCP_BIND_ADDRESS` the same way. This is defense in
   depth, not a substitute for (1): Docker engines before the loopback-DNAT fix
   could reach a loopback publication from off-box via `route_localnet`, and a
   specific interface IP must be assigned on the host at every container start.

Agents created before this release still publish SSH on every interface until
they are recreated; the SSH grant response names them, and the one-shot steps
are in [`docs/migrations/AGENT_SSH_BIND_2026-11.md`](migrations/AGENT_SSH_BIND_2026-11.md).

The webhook URLs and the auto-detected MCP URL Trinity shows take their scheme
from the proxy's `X-Forwarded-Proto`: a proxy that sends `https` gets
`https://<host>/api/webhooks/…` and `https://<host>/mcp`. A proxy that sends no
such header gets `http://` URLs; set **Settings → MCP Server URL** to override
the MCP one.

The `cloudflared` service is **profile-gated** (`profiles: ["tunnel"]`), so it
does not start just because `TUNNEL_TOKEN` is set. `start.sh --hosted` activates
the profile for you when the token is present; any other invocation needs it
passed explicitly:

```bash
docker compose -f docker-compose.hosted.yml --profile tunnel up -d
# or: COMPOSE_PROFILES=tunnel docker compose -f docker-compose.hosted.yml up -d
```

Check it actually came up — `docker ps | grep cloudflared`. A missing tunnel
container is silent, and leaves the instance in exactly the plain-HTTP state
this table says to avoid.

A provisioned DigitalOcean droplet — the Marketplace image (#2281) or one created
by `scripts/deploy/trinity-do-create.sh`, both through `start.sh --provision` — is
a special case: it comes up on a bare public IP with no domain, which is why
provisioning installs Caddy with Let's Encrypt's short-lived IP certificates, and
why Trinity's first-run overlay carries a **Secure this instance** step there
(#2380, ent#581) prompting for a real domain, then a Cloudflare Tunnel. That step
is gated on install provenance and never appears on an install like this one. A
Marketplace droplet also boots with **no admin account**: the first person to
open it in a browser creates one at `/setup` (ent#580) — see Security
Recommendations below for what that means before you open it. A
`trinity-do-create.sh` droplet does the same: the installer asks for no
password, so none reaches the droplet's user-data.

Provenance is written by whatever provisions the box (in this repo,
`start.sh --provision`) — `TRINITY_INSTALL_SOURCE` in
`.env` (`do-marketplace` / `vultr-marketplace` / `aws-marketplace` / `do-script` /
`aws-script` / `script`), read once
at first boot and recorded permanently. Setting it by hand afterwards does nothing: the
recorder never overwrites an existing value and the API refuses to write or
clear it, because a gate that can be self-asserted is not a gate. Leave it unset
on an ordinary install — the guide then renders nowhere, which is the intent.

## AWS (EC2)

Three ways onto EC2, all running the same installer (`start.sh --provision --cloud aws`):

| Path | What you do | Admin account |
|---|---|---|
| AWS Marketplace AMI (listing pending) | Subscribe, then Launch from Website | Open `https://<public IP>/`, enter the instance ID, set a password |
| CloudFormation Launch Stack (`packer/aws/trinity.cfn.yaml`) | Create the stack; it adds an Elastic IP and a security group for 80/443 | Same; the stack outputs show the URL and the instance ID |
| Script on your own Ubuntu 24.04 instance | Run the commands below | Same, unless you supply `ADMIN_PASSWORD` |

**Instance.** x86_64, 8 GiB of memory (`t3a.large` is the default), Ubuntu 24.04,
a public IPv4 address (auto-assigned or an Elastic IP), and a security group
allowing TCP 80 and 443 from anywhere. Keep 22 closed or limited to your own
address. The instance needs no IAM role.

**Script install.** On a fresh instance, as root:

```bash
git clone --depth 1 --branch <release tag> https://github.com/abilityai/trinity.git /opt/trinity
cd /opt/trinity
./scripts/deploy/start.sh --provision --cloud aws --hosted --unattended
```

It reads the public IP from the instance metadata service (IMDSv2), installs
Docker, Caddy and the host firewall, obtains a Let's Encrypt certificate for the
IP, and starts Trinity. Provenance is recorded as `aws-script`; the AMI records
`aws-marketplace`.

**First admin.** With no `ADMIN_PASSWORD` in the environment or `.env`, an AWS
install writes this instance's ID (from IMDSv2) to `trinity-data/setup-claim` and
sets `ADMIN_PASSWORD_SOURCE=instance-id`. `/setup` asks for the instance ID
(EC2 console → Instances → Instance ID, starting `i-`) before it creates the
admin, so someone who finds the IP cannot take the instance. Supply
`ADMIN_PASSWORD=...` in the environment to skip the claim.

**Stop/start.** EC2 gives an instance without an Elastic IP a new public IPv4
after a stop/start. `trinity-ip-refresh.timer` checks the metadata service a
minute after boot and every five minutes after that. When the address changed it
rewrites the Caddyfile and the certificate, rewrites `FRONTEND_URL` only if it
still points at the old IP (a domain you set is kept), and recreates the backend
from the images already on the instance. It never pulls or upgrades Trinity, and
it logs only when something changed or failed. If the Caddyfile was edited by hand
since Trinity wrote it, the new address is **not applied at all** — `.env`, Caddy
and the backend all stay on the old one — and every tick logs why, until you move
your own sites to `/etc/caddy/Caddyfile.d/*.caddy` and run `start.sh --provision
--cloud aws --refresh-ip --caddy-overwrite` once. Allow a few minutes after a start before opening the new address. An
Elastic IP avoids the change altogether.

**No public IPv4.** `start.sh` stops with "this EC2 instance has no public IPv4
address" after recording everything that needs no address and installing the
refresh timer. Attach an Elastic IP (or a public address); within five minutes
the timer finishes the setup and starts Trinity, with no SSH needed.

**Metadata service.** Agent containers cannot reach `169.254.169.254`
(`docker-firewall.sh` drops link-local traffic from containers). The instance
metadata service holds user data and any instance-role credentials.

**The CloudFormation template** creates the instance in a default subnet of the
region's default VPC, or in the subnet you give as `SubnetId` (with its `VpcId`).
The instance gets a public IPv4 address whatever the subnet's auto-assign
setting. The AMI is published in us-east-1 only.

**Building the AMI:** [packer/aws/README.md](../packer/aws/README.md).

## Configuration

> **Database backend:** every compose file runs a bundled PostgreSQL service, and `start.sh`
> generates `POSTGRES_PASSWORD`. Running compose directly, set it yourself. SQLite is refused at
> boot (#4175): see [SQLITE_TO_POSTGRES.md](migrations/SQLITE_TO_POSTGRES.md) and
> [POSTGRESQL_SETUP.md](POSTGRESQL_SETUP.md).

### Required Environment Variables

Edit `.env` with these required settings:

```bash
# Security - REQUIRED (generate with: openssl rand -hex 32)
SECRET_KEY=your-secret-key-here

# Admin credentials for dev mode
ADMIN_USERNAME=admin
ADMIN_PASSWORD=your-secure-password

# Anthropic API Key - Required for Claude-powered agents
ANTHROPIC_API_KEY=sk-ant-your-api-key
```

### Google API Key (Optional - for Gemini-powered agents)

To use Gemini CLI as an alternative runtime (free tier with 1M token context):

```bash
# Get from: https://makersuite.google.com/app/apikey
GOOGLE_API_KEY=your-google-api-key
```

See [Gemini Support Guide](GEMINI_SUPPORT.md) for details on multi-runtime configuration.

### GitHub Templates (Optional)

To use GitHub-based agent templates (private repositories), add your GitHub Personal Access Token:

```bash
# GitHub PAT for cloning private template repos
# Get from: https://github.com/settings/tokens (classic token with 'repo' scope)
GITHUB_PAT=github_pat_xxxxx
```

**How it works:**
- On startup, the backend automatically uploads the PAT to Redis
- GitHub templates in `config.py` reference this credential
- When creating an agent from a GitHub template, the PAT is used to clone the repo

**Note:** The PAT is stored in Redis with a fixed credential ID (`github-pat-templates`). If you update the PAT in `.env`, restart the backend to sync it to Redis.

### Authentication

Trinity supports two login methods:

#### Email Login (Primary)
Users enter email → receive 6-digit code → login. Configure email provider:
```bash
EMAIL_PROVIDER=console  # console (dev: sends nothing, logs recipient and subject only), smtp, sendgrid, resend
```

For local development, use `console`. It sends nothing and logs the recipient and subject only; to read sign-in codes from the backend log, also set `EMAIL_CONSOLE_LOG_BODY=true` in `.env` (it is passed through by `docker-compose.yml` only).

Manage allowed emails in Settings → Email Whitelist.

#### Admin Login
Password-based login for admin user:
```bash
ADMIN_PASSWORD=your-secure-password
```

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                      Trinity Platform                        │
├─────────────────────────────────────────────────────────────┤
│  Frontend (Vue.js)  │  Backend (FastAPI)  │  MCP Server     │
│      Port 80        │     Port 8000       │    Port 8080    │
├─────────────────────────────────────────────────────────────┤
│  Redis (secrets)    │  PostgreSQL (data)  │  Vector (logs)  │
│   Internal only     │   /data volume      │  Internal only  │
├─────────────────────────────────────────────────────────────┤
│                    Agent Containers                          │
│  ┌─────────┐  ┌─────────┐  ┌─────────┐                     │
│  │ Agent 1 │  │ Agent 2 │  │ Agent N │  ...                │
│  │ SSH:2222│  │ SSH:2223│  │ SSH:222N│                     │
│  └─────────┘  └─────────┘  └─────────┘                     │
└─────────────────────────────────────────────────────────────┘
```

## Data Persistence

| Data | Location | Backup Strategy |
|------|----------|-----------------|
| PostgreSQL (users, agents) | `postgres-data` volume | Automatic `pg_dump` under `trinity-data/backups/` |
| Redis (credentials) | Docker volume | Redis RDB snapshots |
| Agent workspaces | Docker volumes | Per-agent backup |

### Backup Script

```bash
# Backup database
./scripts/deploy/backup-database.sh ./backups/

# Restore from backup (SQLite installs only)
./scripts/deploy/restore-database.sh ./backups/trinity_backup.db
```

`restore-database.sh` restores a SQLite file and does not read `DATABASE_URL`. On a PostgreSQL install it writes a file the backend never reads. Restore PostgreSQL from the `pg_dump` under `trinity-data/backups/` with `pg_restore`.

## Troubleshooting

### View Logs

```bash
# All services
docker compose logs -f

# Specific service
docker compose logs -f backend
docker compose logs -f frontend

# Agent container
docker logs agent-myagent
```

### Common Issues

**Agent creation fails**
- Check if `trinity-agent-base` image exists: `docker images | grep trinity-agent-base`
- Rebuild: `./scripts/deploy/build-base-image.sh`

**Stale platform images after a `git pull` (issue #557)**

Symptom: `start.sh` finishes with "Trinity Agent Platform - Ready!", but
the UI shows "Disconnected" and `curl http://localhost:8000/health`
returns connection refused. `docker compose ps` shows `trinity-backend`
as `Up`, yet the backend logs are full of:

```
File "/app/main.py", line N, in <module>
    from <some_package> import <something>
ModuleNotFoundError: No module named '<some_package>'
```

Cause: backend source is bind-mounted from your working tree, but the
**Python environment is baked into the platform image at build time**.
After a `git pull` that adds a new dependency to
`docker/backend/Dockerfile`, `docker/scheduler/requirements.txt`,
`src/frontend/package.json`, or `src/mcp-server/package.json`, the new
source runs against the old image's environment and the import fails.
Compose keeps respawning the crash-looping worker, so port 8000 never
binds.

Fix: rebuild the affected platform images and restart, then `start.sh`
will boot a healthy stack.

```bash
docker compose build      # or: docker compose build backend frontend mcp-server scheduler
docker compose up -d
```

If you frequently pull `dev`, alias this to a single command in your
shell — Trinity does not currently auto-detect the staleness on
`start.sh` because the cost of doing so on every cold start is too high
relative to how rarely the failure occurs (see #557 for the discussion).
For the explicit upgrade path, `./scripts/deploy/update.sh` wraps preflight +
backup + checkout + rebuild + restart + published-URL verification, and
rebuilds whichever platform images the update needs (#3007).

**"400 Request Header Or Cookie Too Large" behind a sign-in proxy**

An authenticating reverse proxy in front of Trinity (oauth2-proxy and similar)
keeps its session in cookies split into 4 KB chunks and sets a CSRF cookie for
every sign-in it starts, and other applications on the same parent domain add
their own cookies. The bundled frontend reads request headers with 4 x 32k
buffers, four times nginx's default. If the browser still gets this error, raise
the buffer size for the frontend in `.env` and recreate the frontend container:

```bash
TRINITY_CLIENT_HEADER_BUFFER_SIZE=64k   # 8k, 16k, 32k (default) or 64k
docker compose -f docker-compose.hosted.yml up -d frontend
```

Any other value stops the frontend container at start with a message naming
the variable. If you previously mounted your own `large_client_header_buffers`
file into `/etc/nginx/conf.d/`, remove it: the setting above takes precedence
over it.

**Redis connection errors**
- Ensure Redis is running: `docker compose ps redis`
- Check Redis logs: `docker compose logs redis`

**Email login not working**
- Check backend logs: `docker compose logs backend`
- Verify EMAIL_PROVIDER is set correctly
- For local dev, use `console`. It sends no mail; the code is in the backend log only with `EMAIL_CONSOLE_LOG_BODY=true` (development compose file)

## OpenTelemetry Metrics (Optional)

Trinity agents can export metrics to an OpenTelemetry collector for external observability tools like Prometheus and Grafana. This leverages Claude Code's built-in OTel support.

### What You Get

| Metric | Description |
|--------|-------------|
| `claude_code.cost.usage` | Cost per API call in USD |
| `claude_code.token.usage` | Token consumption (input/output/cache) |
| `claude_code.lines_of_code.count` | Code added/removed |
| `claude_code.session.count` | Session lifecycle tracking |
| `claude_code.active_time.total` | Active usage duration |

### Quick Start

1. **Enable OTel in your `.env`**:
   ```bash
   OTEL_ENABLED=1
   OTEL_COLLECTOR_ENDPOINT=http://trinity-otel-collector:4317
   ```

2. **Restart the backend**:
   ```bash
   docker-compose restart backend
   ```

3. **Create new agents** - They will automatically export metrics

See `docs/drafts/OTEL_INTEGRATION.md` for full collector configuration and Grafana dashboard setup.

## Security Recommendations

1. **Set `ADMIN_PASSWORD` before first boot — that is what closes the setup window.**
   First-time setup (`/setup` → create the admin account) is **unauthenticated by
   design** so it works on an install that has no admin yet, and it carries **no
   setup token** (removed in trinity-enterprise#49 to keep self-hosted bring-up
   frictionless).

   Since #2381 the endpoint refuses whenever a usable admin account already
   exists — not merely once setup has been "completed", which on a fresh install
   was a flag that said `false` while a real admin sat in the database. So an
   install that boots with `ADMIN_PASSWORD` set is **never** in the vulnerable
   window: the admin is provisioned during startup and the endpoint is closed
   before the first request is served. `scripts/deploy/start.sh` refuses to run
   without one (auto-generating it under `--unattended`), so following it is
   sufficient. `docker-compose.prod.yml` refuses to render with `ADMIN_PASSWORD`
   unset **or** blank. `docker-compose.hosted.yml` alone refuses only an
   **unset** one and renders an **explicitly blank** one (`ADMIN_PASSWORD=`, as
   `.env.example` ships it) — that is the marketplace claim path below, which
   `start.sh --hosted` marks with `ADMIN_PASSWORD_SOURCE=browser`. Without that
   marker the hosted file passes `ADMIN_PASSWORD_SOURCE=unset` and `/setup`
   refuses to create an admin, so a hand-run hosted stack with a blank password
   is not claimable either: set the password in `.env` and restart.

   The window is still open on an install with **no** admin — a blank
   `ADMIN_PASSWORD`, or a hand-rolled backend — because there the wizard is the
   only way in. Until you create that account, **anyone who can reach the URL can
   claim it.** On such an instance reachable by anyone other than you (a public
   IP, a shared network), keep it behind a **tunnel/VPN or otherwise
   network-restricted** until you have created the admin account. On localhost /
   a trusted LAN this is a non-issue. After setup, login is fully authenticated
   and the window is closed.

   **DigitalOcean droplets are claimed in the browser — an accepted risk.**
   This covers the Marketplace 1-Click and the `trinity-do-create.sh` script
   install (`TRINITY_INSTALL_SOURCE=do-script`), and the Vultr Marketplace
   server. DigitalOcean's 1-Click create page has no input form, and the script
   install puts no password in user-data (#3799), so the droplet boots with
   **no admin account**, and the first
   person to open `https://<droplet-ip>` creates it — email, password,
   product-updates consent — without ever opening a terminal (ent#580). Between
   creating the droplet and that first visit, **anyone who finds its IP can claim
   it instead.** This was accepted on 2026-09-10: the window is the operator's
   responsibility, the instance holds nothing at that moment, and a squatted
   droplet can simply be destroyed and recreated. To keep the window short:

   - open the droplet's URL right after creating it (first boot takes about
     ninety seconds) and create the admin account straight away; or
   - until you have claimed it, restrict port 443 to your own IP with a cloud
     firewall. Leave port 80 open: Let's Encrypt validates the droplet's IP
     certificate over it, and it serves nothing but a redirect to HTTPS; or
   - supply the password at create time instead — `#cloud-config` `write_files`
     to `/etc/trinity/admin-password`, see
     [`packer/digitalocean/README.md`](../packer/digitalocean/README.md). That
     droplet boots with the admin already provisioned and never shows the
     wizard. The password stays in the droplet's user-data for the droplet's
     life ([#3942](https://github.com/abilityai/trinity/issues/3942)).

   If a droplet you have never opened sends you to the login page rather than
   the "create your admin account" screen, someone else got there first:
   destroy it and create another. On a claimed droplet `.env` keeps
   `ADMIN_PASSWORD` blank on purpose — the password lives only in the database,
   and reboots and `start.sh --hosted` updates leave it alone. Forgotten it?
   Set `ADMIN_PASSWORD` in `/opt/trinity/.env` and re-run `start.sh --hosted`;
   the backend adopts it on the next boot.

   Note the corollary: after a provisioned first boot there is no wizard, so
   binding an admin **sign-in email** is a post-login step in
   Settings → General — the dashboard prompts for it.
2. **Get a marketplace install off the open internet.** A one-click droplet is
   reachable from the moment it boots — acceptable for evaluation, which is what
   the listing is for, and not a posture to leave a working instance in. The
   step-by-step path (bare IP → domain → Cloudflare Tunnel, or a private network
   instead, with a verification step for each) is
   [Hardening a Marketplace Install](user-docs/guides/deploying/hardening.md).
   The TLS choices themselves are summarised under
   [TLS on a bare VM](#tls-on-a-bare-vm) above.
3. **Firewall the container ports with `DOCKER-USER`, not ufw alone.** Docker
   publishes past the host firewall; on a hand-installed VM run
   `sudo ./scripts/deploy/docker-firewall.sh` (what `--provision` does for you).
   Agent SSH ports are published on `127.0.0.1` by default
   (`AGENT_SSH_BIND_ADDRESS`); agents created before that default existed keep
   publishing on every interface until recreated — see
   [Firewall: Docker publishes past ufw](#firewall-docker-publishes-past-ufw).
4. **Never expose Redis externally** - Keep it internal only
5. **Use strong SECRET_KEY** - Generate with `openssl rand -hex 32`
6. **Use email whitelist** - Restrict access to approved email addresses only
7. **Regular backups** - Automate database backups
8. **Keep Docker updated** - Regular security patches
