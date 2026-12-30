# Deploying Trinity

Trinity is the operating system for the AI-native company — open source, self-hosted, that you own. It deploys, orchestrates, and governs fleets of AI agents on your own hardware, and it is model-agnostic: each agent runs on Claude Code, Gemini CLI or OpenAI Codex. You run it yourself, on your own machine or server, so your agents and their data stay inside your own perimeter. Setup takes about two minutes with prebuilt images, or up to 15 minutes when you build from source.

> 📺 **Watch:** [I Built a DevOps Agent That Deploys Other Agents](https://youtu.be/8RozanPd14Y) *(Apr 2026)* · [Control My DGX Spark From Anywhere](https://youtu.be/epDBrEtg4nE) *(Jan 2026)* · [all videos](../videos.md)

## Install Paths

| Path | Command | Best for | Guide |
|---|---|---|---|
| **Local, build from source** | `./scripts/deploy/start.sh` | Your own machine, development, hot reload | [Local Development](deploying/local-development.md) |
| **Server, prebuilt images** | `./scripts/deploy/start.sh --hosted` | Any Linux VM — serving in about two minutes, no on-box builds | [Single Server → Prebuilt images](deploying/single-server.md#option-a-prebuilt-images-recommended) |
| **Server, build from source** | `docker compose -f docker-compose.prod.yml up -d` | Servers that build their own images (custom patches, enterprise overlay) | [Single Server → Build from source](deploying/single-server.md#option-b-build-from-source) |
| **DigitalOcean Marketplace 1-Click** | Create a Droplet from the Trinity image | HTTPS at the Droplet's IP with zero input; claim the admin account in the browser; upgrade to a domain later | [Single Server → DigitalOcean 1-Click](deploying/single-server.md#digitalocean-marketplace-1-click) |
| **DigitalOcean, from your terminal** | `scripts/deploy/trinity-do-create.sh` (needs `doctl`) | Same result as the 1-Click, created from your terminal instead of the control panel | [Deploy on DigitalOcean](deploying/digitalocean.md) |
| **AWS Marketplace AMI** | Subscribe on the [AWS Marketplace listing](https://aws.amazon.com/marketplace/pp/prodview-q6f3biwa662o2), launch the AMI from the EC2 console | Trinity in your own AWS account and VPC with nothing to install: HTTPS at the instance's public IP, and you claim the admin account in the browser with the EC2 instance ID | [Deploy on AWS → Marketplace AMI](deploying/aws.md#aws-marketplace-ami) |
| **AWS EC2, from a shell** | `start.sh --provision --cloud aws --hosted --unattended` on your own Ubuntu 24.04 instance | The same provisioned install on an instance you already have, or where you want the admin password set up front; a CloudFormation template ships in the repo | [Deploy on AWS](deploying/aws.md) |
| **Vultr** | `start.sh --provision --cloud vultr --hosted --unattended` on your own Ubuntu 24.04 instance | The same provisioned install on a Vultr instance | [Single Server → Vultr](deploying/single-server.md#vultr) |

All eight paths share one installer (`scripts/deploy/start.sh`), one `.env` contract, and one set of day-two procedures ([Upgrading](deploying/upgrading.md), [Backup and Restore](deploying/backup-and-restore.md), [Monitoring](deploying/monitoring.md)). Fresh server installs from prebuilt images run on a bundled PostgreSQL database; SQLite reached end-of-support on September 1, 2026 (see [Single Server → Database backend](deploying/single-server.md#database-backend)).

For a server, pick the size before you create it: start at 4 vCPU / 8 GB RAM / 80 GB disk and see [Sizing Your Server](deploying/capacity-planning.md) for larger fleets.

## Option A: Local, from Source

> **Tip:** the install runs one-shot with `./scripts/deploy/start.sh --unattended` (generates and prints the admin password), or is driven end to end by an AI coding agent via the runbook at [`docs/AGENT_INSTALL_GUIDE.md`](../../AGENT_INSTALL_GUIDE.md). `./quickstart.sh` is an alias for `start.sh` (`--defaults` means `--unattended`).

### Requirements

- Docker Desktop (or Docker Engine + the Docker Compose v2 plugin — `docker compose`, no hyphen)
- Git
- 8 GB RAM
- Modern web browser

### Step 1: Clone the repo

```bash
git clone https://github.com/abilityai/trinity.git
cd trinity
```

### Step 2: Configure `.env`

```bash
cp .env.example .env
```

Set **`ADMIN_PASSWORD`** (12+ characters) — the one required edit. `start.sh` refuses to run while it is blank, or generates one under `--unattended`.

`start.sh` generates everything else that is blank on first run and writes it back to `.env`: `SECRET_KEY`, `INTERNAL_API_SECRET`, `CREDENTIAL_ENCRYPTION_KEY`, `AGENT_AUTH_SECRET`, both Redis passwords, and `DOCKER_GID`. Once generated, **do not change** `CREDENTIAL_ENCRYPTION_KEY` (encrypted credentials become unrecoverable) or `AGENT_AUTH_SECRET` (every running agent's token stops working until it is recreated).

**Port conflicts:** The frontend binds `:80` by default. If another process already holds `:80`, add `FRONTEND_PORT=8090` (or any free port) to `.env`. `start.sh` warns about busy ports before it starts.

### Step 3: Build the base agent image (optional)

```bash
./scripts/deploy/build-base-image.sh
```

This builds `trinity-agent-base:latest` — the Docker image every agent container inherits. It takes 5–10 minutes on first run. **You can skip it:** `start.sh` builds the image when it is missing (or, under `--hosted`, pulls it from GHCR instead).

### Step 4: Start services

```bash
./scripts/deploy/start.sh
```

Starts all platform services (backend, frontend, MCP server, Redis, scheduler, Vector, OTel collector), waits up to 180 seconds for the backend to report healthy, then prints the access URLs and a next-steps card (including the generated admin password under `--unattended`).

Open `http://localhost` (or `http://localhost:$FRONTEND_PORT` if you remapped) and log in with `admin` + the password from `.env`. Because `ADMIN_PASSWORD` was set, the admin account already exists — there is no setup screen. The Dashboard then opens the first-run setup sequence; connecting a Claude credential is its one required step. See [First-Time Setup](../getting-started/setup.md) for what a fresh install contains.

To change the admin password later, sign in as `admin` and use the **Password** panel under **Settings → General** (current password, new password, confirm). The change survives restarts and upgrades, and signs out every other session. Then update `ADMIN_PASSWORD` in `.env` too, because the MCP server's legacy password sign-in and any scripts still read it there. The backend re-applies `ADMIN_PASSWORD` only when the value in `.env` changes, so to reset a forgotten password set a new value there and recreate the backend container (`docker compose up -d backend`) — a plain `restart` does not re-read `.env`.

### Step 5: Connect from Claude Code

Create an MCP API key first:
1. Log in to the web UI
2. Go to **Settings → MCP Keys**
3. Create a new key and copy it

Then connect:

```bash
/trinity:connect

# When prompted, enter:
# URL: http://localhost:8080/mcp
# API Key: (your MCP API key from Settings → MCP Keys)
```

On a fresh install, turn on **External MCP access** under Settings → MCP Keys first: until an admin does, every client outside the Trinity server — Claude Code on the same machine included — is refused with `external_mcp_access_off`. See [MCP Server](../integrations/mcp-server.md#external-mcp-access).

Alternatively, for email-verified login: when prompted, enter your email and follow the verification code flow.

### Step 6: Deploy your first agent

```bash
/trinity:onboard
```

## Option B: Server with Prebuilt Images

On a server, pull-only is the path you want: every platform image and the agent base image are published to GHCR on each release, so nothing is compiled on the box.

```bash
git clone https://github.com/abilityai/trinity.git && cd trinity
cp .env.example .env                    # set ADMIN_PASSWORD, ANTHROPIC_API_KEY, ...
echo 'TRINITY_IMAGE_TAG=v0.9.5' >> .env  # pin a release; `latest` moves on every release
./scripts/deploy/start.sh --hosted --unattended
```

A fresh hosted install starts on the PostgreSQL service bundled in the hosted compose file; `start.sh` generates its password. The repository checkout must stay beside the compose file (it mounts `./config/*`), and upgrades are a re-run of `start.sh --hosted` with a new `TRINITY_IMAGE_TAG` — not a bare `docker compose pull`. Full details, the tunnel and TLS choices, and the "which compose files go together" table: [Single Server → Prebuilt images](deploying/single-server.md#option-a-prebuilt-images-recommended).

## Option C: DigitalOcean Marketplace 1-Click

Trinity is listed on the [DigitalOcean Marketplace](https://marketplace.digitalocean.com/apps/trinity). Create a Droplet from the Trinity image there, or search **Trinity** under **Marketplace** when you create a Droplet in the control panel (4 GB RAM minimum, 8 GB recommended). First boot obtains a Let's Encrypt certificate for the Droplet's own IP and runs `start.sh --hosted --unattended` from the images baked into the snapshot — Trinity is serving over HTTPS about ninety seconds later with no input from you. **No admin account exists yet:** open `https://<droplet-ip>` and the first visitor creates it (email + password) at `/setup`, logged straight in. Do that right after creating the Droplet — until then, anyone who finds the IP can claim it. No terminal is needed and no password is ever printed. To choose the password before first boot instead, supply it as cloud-init user-data.

After the first login, the first-run setup opens with a **Secure this instance** step that walks you through adding a real domain and, optionally, a Cloudflare Tunnel. Details: [Single Server → DigitalOcean 1-Click](deploying/single-server.md#digitalocean-marketplace-1-click).

## Option D: DigitalOcean from your terminal

`scripts/deploy/trinity-do-create.sh` runs on your own machine with `doctl` signed in. It asks for a region and a name, creates a stock Ubuntu Droplet whose first boot runs the same provisioning as the 1-Click, and prints the HTTPS address when it answers. As on the 1-Click, you open that address and create the admin account there, then connect Claude in the setup that opens.

Step by step, from installing `doctl` to adding a domain: [Deploy on DigitalOcean](deploying/digitalocean.md). Reference summary beside the 1-Click: [Single Server → DigitalOcean installer](deploying/single-server.md#digitalocean-installer-script).

## Option E: AWS

**Marketplace AMI (nothing to install).** Trinity is on the [AWS Marketplace](https://aws.amazon.com/marketplace/pp/prodview-q6f3biwa662o2) as an AMI with Docker, Caddy, a host firewall and the Trinity release baked in, so first boot pulls nothing but the certificate. Subscribe, launch it on a large or xlarge instance (`t3a.large` and up) with a public IPv4 address and a security group open on 80 and 443, then open `https://<public-ip>/` once first boot finishes a few minutes later. The setup form asks for the **EC2 instance ID** before it creates the admin, so someone who finds the IP cannot claim it. The software is free; you pay AWS for the instance. Sizes, first boot and what to check: [Deploy on AWS → Marketplace AMI](deploying/aws.md#aws-marketplace-ami).

**Script install (your own instance).** On your own EC2 instance (x86_64, 8 GiB, Ubuntu 24.04, public IPv4, security group open on 80 and 443), as root:

```bash
git clone --depth 1 --branch <release-tag> https://github.com/abilityai/trinity.git /opt/trinity
cd /opt/trinity
./scripts/deploy/start.sh --provision --cloud aws --hosted --unattended
```

It installs Docker, Caddy with a certificate for the instance's IP, and the host firewall, then Trinity — the same result as the AMI, on an instance you already have, with the option to set the admin password up front (otherwise it takes the same instance-ID claim). On both paths a timer follows a changed public IP after a stop/start. Full procedure, the CloudFormation template, and recovery: [Deploy on AWS](deploying/aws.md).

## Key URLs (Self-Hosted)

| Service | Local (dev compose) | Server (prod / hosted compose) |
|---------|-----|-----|
| Web UI | http://localhost | `https://trinity.your-domain.com` |
| Backend API docs | http://localhost:8000/docs | `http://your-server:8000/docs` |
| MCP Server | http://localhost:8080/mcp | `https://trinity.your-domain.com/mcp` — the production frontend proxies `/mcp` to the MCP server, so an install that exposes only 80/443 still serves MCP (port 8080 also works where it is reachable; a fresh install publishes it on `127.0.0.1` only). Outside clients need External MCP access on (Settings → MCP Keys) |

## Managing Services (Self-Hosted)

```bash
# Stop all services (preserves agent containers) — picks the right compose file
./scripts/deploy/stop.sh

# Start all services (add --hosted on a hosted install)
./scripts/deploy/start.sh

# View backend logs (hosted installs: add -f docker-compose.hosted.yml)
docker compose logs -f backend

# Rebuild platform services after code changes and start the new images
# (source installs only; on a server add the -f files it was started with to both)
docker compose build --no-cache backend frontend mcp-server scheduler
docker compose up -d
```

> **Do not use `docker compose down`** to stop a running instance — it destroys the agent network. Agent containers are created with Docker's `unless-stopped` restart policy, so after a `down` every agent sits in a restart loop against a network that no longer exists. Use `./scripts/deploy/stop.sh` (which runs `docker compose stop`) instead. If it already happened: `docker rm -f` the stale agent containers and start them again from the UI — their workspace volumes are untouched.

Hosted installs opt out of compose's default file merge, so every day-two compose command needs `-f docker-compose.hosted.yml`; `stop.sh` reads the running stack's own label and picks the file for you.

## Upgrading

Full procedure with pre-flight, verification and rollback: [Upgrading](deploying/upgrading.md). In short:

**Source install**

```bash
# 1. Back up the database first (dev volume shown — server paths and PostgreSQL:
#    see Backup and Restore; the platform also takes a pre-migration copy at boot)
docker run --rm \
  -v trinity_trinity-data:/data \
  -v ~/backups:/backup \
  alpine cp /data/trinity.db /backup/trinity-$(date +%Y%m%d-%H%M%S).db

# 2. Pull latest changes
git pull origin main

# 3. Rebuild platform services (NOT the base image — separate step)
docker compose build --no-cache backend frontend mcp-server scheduler

# 4. Start the new images (`restart` would keep the old ones)
docker compose up -d

# 5. Verify health
./scripts/deploy/verify-platform.sh
```

On a server that runs `docker-compose.prod.yml`, steps 3 and 4 need the `-f` files the install was started with, the enterprise overlay included — see [Upgrading → Step 4](deploying/upgrading.md#step-4-start-the-new-images).

**Hosted (pull-only) install**

```bash
echo 'TRINITY_IMAGE_TAG=v0.9.1' >> .env     # the release you want (last line wins)
git fetch --tags && git checkout v0.9.1    # keep compose files + config in step with the images
./scripts/deploy/start.sh --hosted         # re-pulls the platform images AND the agent base image
```

To roll back: restore the DB backup → check out the previous commit or set the previous tag → rebuild and `docker compose up -d` (source) or re-run `start.sh --hosted` (hosted).

## Health Verification

Run after any change to confirm the platform services are healthy:

```bash
./scripts/deploy/verify-platform.sh
```

It checks Docker, the six core containers, the HTTP health endpoints, the base agent image, and that `.env` carries `SECRET_KEY`, `CREDENTIAL_ENCRYPTION_KEY` and `ADMIN_PASSWORD`. Or check manually:

| Probe | Command | Expected |
|---|---|---|
| Backend | `curl -s http://localhost:8000/health` | `{"status":"healthy",...}` |
| Scheduler | `curl -s http://localhost:8001/health` | `{"status":"healthy","active_schedules":N}` |
| Frontend | `curl -s -o /dev/null -w '%{http_code}' http://localhost` | `200` |
| Redis | `docker exec trinity-redis redis-cli ping` | `PONG` |
| MCP Server | `curl -s http://localhost:8080/health` | HTTP 200 |
| Vector | `docker exec trinity-vector wget -q -O - http://127.0.0.1:8686/health` | Non-empty response |

> The scheduler's port 8001 is not published to the host by any compose file, so probe it from inside its container: `docker exec trinity-scheduler curl -sf http://localhost:8001/health`. `verify-platform.sh` treats a failed scheduler probe as a warning for this reason.

## Resource Thresholds

Monitor these metrics to catch problems before they cascade:

| Metric | Warning | Critical | Action |
|---|---|---|---|
| Backend `/health` | — | not 200 | Restart `trinity-backend` |
| Scheduler `/health` | — | not 200 | Restart `trinity-scheduler` |
| Agent context usage | >75% | >90% | Reset agent context or restart agent container |
| Host CPU | >80% | >95% | Investigate runaway processes |
| Host memory | >85% | >95% | Check container memory limits |
| Disk free | <20% | <5% | Prune Docker, archive logs |
| Error rate (per hour) | >10 | >50 | Inspect `platform.json` log |
| Container restarts | any | repeated | `docker logs <container>` |
| `trinity.db` size | >1 GB | >5 GB | Archive old data |
| Vector log size | >5 GB | >10 GB | Trigger archival rotation |

## Common Recovery Patterns

**Agent stuck at >90% context** → Restart the agent container:
```bash
docker restart <agent-container-name>
```

**"network not found" when starting an agent, or agents looping in `Restarting`** → `docker compose down` removed the agent network. Recreate the network, remove the stale agent containers, and start them again from the UI (their workspace volumes survive):
```bash
docker compose up -d                 # recreates the missing network
docker rm -f <agent-container-name>  # then start the agent from the UI (or POST /api/ops/fleet/restart for the whole fleet)
```

**Database locked** → Multiple writers contending. Check for duplicate backend processes:
```bash
docker ps | grep trinity-backend
```
There should be exactly one.

## Backups

Trinity backs up its own database: nightly at **03:30 UTC** plus a pre-migration copy at boot, under `backups/` in the data directory (`/data/backups/` inside the backend container), verified and retention-pruned. Status without a shell: `GET /api/settings/retention` → `backup`. The artifacts live on the same disk as the database, so ship them off-host for disaster recovery. Everything else — manual on-demand copies, restore, PostgreSQL — is in [Backup and Restore](deploying/backup-and-restore.md).

## Managing a Running Instance (Ops Agent)

Once Trinity is running — locally or on a server — the **[trinity-ops-public](https://github.com/abilityai/trinity-ops-public)** repo gives you a Claude Code ops agent for day-to-day operations.

```bash
git clone https://github.com/abilityai/trinity-ops-public.git
cd trinity-ops-public

cp .env.example .env
# Set SSH_HOST (leave blank if Trinity runs on this machine)

claude  # launch the ops agent
```

| Skill | What it does |
|-------|-------------|
| `/status` | Health check — backend, containers, Redis, version |
| `/logs <service>` | View logs for any service or agent |
| `/restart [service\|all]` | Restart services with health verification |
| `/update` | Back up, pull latest, rebuild, restart, verify — on a hosted install (`COMPOSE_FILE=docker-compose.hosted.yml`) it runs `start.sh --hosted` instead of building |
| `/diagnose` | Full error scan — logs, restarts, disk, DB integrity |
| `/rollback` | Rollback to previous commit + optional DB restore |
| `/cleanup` | Prune Docker images, build cache, old backups |

**Provisioning guides** (for new server setup): Hetzner, GCP, AWS, DigitalOcean, Vultr, and localhost — all in `provision/`. The full skill list is in [Ops Agent](deploying/ops-agent.md).

## Detailed Deployment Guides

Step-by-step guides for each deployment scenario:

| Guide | What it covers |
|---|---|
| [Local Development](deploying/local-development.md) | Docker Desktop, dev compose, hot reload, what `start.sh` generates |
| [Deploy on DigitalOcean](deploying/digitalocean.md) | One command from your terminal to an HTTPS Droplet: `doctl` and an optional domain; you connect Claude on first sign-in |
| [Deploy on AWS](deploying/aws.md) | The Marketplace AMI, the script install on your own EC2 instance, the instance-ID admin claim, the IP-refresh timer, the CloudFormation template |
| [Single Server](deploying/single-server.md) | Linux VPS: prebuilt images (`--hosted`) or build from source, the DigitalOcean 1-Click and installer script, Vultr, the database backend, every `.env` key and which compose forwards it, Redis dual-password setup, which compose files go together |
| [Public Access](deploying/public-access.md) | Cloudflare Tunnel, TLS postures, webhook surface, Slack/Telegram/WhatsApp integrations, `/mcp` through the tunnel |
| [Hardening a Marketplace Install](deploying/hardening.md) | Bare IP → domain → tunnel or private network, and how to verify each stage |
| [Upgrading](deploying/upgrading.md) | Pre-flight → backup → rebuild or re-pull → restart → verify → rollback |
| [Backup and Restore](deploying/backup-and-restore.md) | Automatic nightly backups, manual copies, restore procedure, PostgreSQL |
| [Monitoring](deploying/monitoring.md) | Six-probe health check, resource thresholds, recovery patterns |
| [Ops Agent](deploying/ops-agent.md) | Automated day-to-day operations via trinity-ops-public |

## Next Steps

- [Building Agents](building-agents.md) — Create and deploy with Claude Code + abilities
- [Using Trinity](using-trinity.md) — Dashboard, agent management, monitoring

## See Also

- [Quick Start](../getting-started/quick-start.md) — 5-minute agent creation
- [Trinity CLI](../cli/trinity-cli.md) — Command-line deployment
- [trinity-ops-public](https://github.com/abilityai/trinity-ops-public) — Ops agent for managing instances
