# Trinity FAQ — Getting Started

> Part of the [Trinity FAQ](README.md). Short, grounded answers with links to the full documentation.

## What is Trinity?

Trinity is the operating system for the AI-native company — open source, self-hosted, that you own. It deploys, orchestrates, and governs fleets of AI agents on your own hardware, and it is model-agnostic: each agent runs on Claude Code, Gemini CLI or OpenAI Codex. Each agent runs in an isolated Docker container, persists memory across sessions, can delegate to other agents, and can run on schedules without human intervention. You interact with the platform through a web UI, a REST API, or MCP tools. See [Overview](../getting-started/overview.md).

## Do I have to use Claude, or can my agents run on other models?

You can mix runtimes. Each agent runs on one of four runtimes — Claude Code (the default), Gemini CLI, OpenAI Codex, or OpenCode — chosen by its template's `template.yaml` when the agent is created; the platform treats their responses the same way. First-run setup still asks you to **Connect Claude** (a Claude subscription token or an Anthropic API key), because that is the one step it will not let you skip and the default runtime needs it. Gemini CLI agents use a Gemini API key, Codex agents use an OpenAI key in their `.env`, and OpenCode agents use the key of their model's provider (for example an OpenRouter key). See [Agent Runtimes](../agents/agent-runtimes.md).

## What do I need to run Trinity on my own machine?

You need Docker Desktop (or Docker with Docker Compose), Git, at least 8GB of RAM, and a modern web browser. Trinity cannot run without Docker — all platform services and every agent run as containers. See [Deploying Trinity](../guides/deploying-trinity.md).

## How do I install Trinity?

Clone the repository from GitHub, copy `.env.example` to `.env`, set `ADMIN_PASSWORD` (the one required edit — the installer refuses to start while it is blank), and run `./scripts/deploy/start.sh` (`./quickstart.sh` is an alias for the same script). The script generates every other secret, starts the backend, frontend, MCP server, Redis, scheduler, and log aggregator, builds the base agent image automatically if it's missing (5–10 minutes on first run), and prints the access URLs once the backend reports healthy. Then open http://localhost and log in as `admin`. For a no-prompt install add `--unattended` (it generates and prints the admin password); on a server, `--hosted` pulls prebuilt images instead of building. See [Setup](../getting-started/setup.md).

## Can I use Trinity without hosting it myself?

Not as a hosted service: Trinity is self-hosted, and there is no managed Trinity hosting offering at the moment. The least infrastructure work is a server of your own. The Trinity 1-Click on the DigitalOcean Marketplace needs no terminal at all, and the DigitalOcean installer creates a Droplet with HTTPS from one command in your terminal. On AWS, the Trinity AMI on the AWS Marketplace launches into your own VPC with nothing to install, and `start.sh --provision --cloud aws` on an Ubuntu 24.04 instance (or the CloudFormation stack) does the same on an instance of your own. Vultr installs through its Marketplace from a first-boot script. `./scripts/deploy/start.sh --hosted` runs prebuilt images on any Linux VM, so nothing is built on the server. Self-hosting is free and keeps all data inside your own perimeter. See [Deploying Trinity](../guides/deploying-trinity.md) and [Deploy on DigitalOcean](../guides/deploying/digitalocean.md).

## What happens the first time I open Trinity in my browser?

On a normal install there is no setup screen: `ADMIN_PASSWORD` in `.env` provisions the admin account at boot, so you go straight to the login page and sign in as `admin`. The one-page "Create your admin account" form at `/setup` (admin email, a 12+ character password with mixed case, a number, and a special character, an optional company name, and an opt-in to security and product-update emails) appears **only on an install with no admin account** — a blank `ADMIN_PASSWORD` brought up without the installer, a hand-rolled backend, or a cloud install created without a password — a DigitalOcean Marketplace 1-Click droplet or a Vultr Marketplace server, which ship this way on purpose so you can create the admin in the browser with no terminal (supply a password when you create the server and no form appears), or an AWS install, whose form also asks for the EC2 instance ID — and the backend refuses it outright once a usable admin exists. If you are in that window, the form is reachable without authentication until you use it, so keep such an instance behind a tunnel, VPN, or firewall until the account exists, or claim a droplet as soon as it is up; the [Deployment FAQ](deployment-and-upgrades.md) covers the claim in detail. After login you land on the Dashboard with the starter fleet, and on a fresh install the first-run setup opens over it. See [Setup](../getting-started/setup.md).

## What is the panel that opens over my Dashboard after I first log in?

That is **first-run setup**: one guided sequence over a Dashboard that does not move underneath it, with a rail on the left listing only the steps your install actually needs, in a fixed order you can step back through. The steps are **Secure this instance** (admins, only on an install provisioned onto a cloud VM — the DigitalOcean 1-Click or installer script, the Vultr Marketplace app, or an AWS install: set a real domain, then optionally a Cloudflare Tunnel), **Sign-in email** (only while the admin account has no email — an install claimed in the browser already collected it; you confirm the address with a 6-digit code mailed to it), **Connect a model** (the one required step: a Claude subscription token or an Anthropic API key, which is checked with Anthropic before it is saved and handed to every agent that had none; or an OpenRouter key or a local model, and then new agents run on OpenCode), **Other keys** (optional: a GitHub token, an email-provider key for sign-in codes, a Gemini key for voice and generated avatars), **Your first agent** (**Show me** opens a seeded agent's chat, **Make me one** creates one from a purpose you pick, **Bring it over** points at migrating an existing fleet, or skip) and **Usage sharing** (the anonymous usage-sharing consent). Every step except **Connect a model** is skippable, and skipping tells you where to find it later; **Finish later** closes the whole sequence and nothing re-opens it on its own. See [Setup → Your First Dashboard](../getting-started/setup.md#your-first-dashboard).

## How do I re-run the first-run setup, or get back to a step I skipped?

Use **Settings → General → First-run setup → Re-run setup**, or add `?onboarding=1` to the Dashboard URL (`http://localhost/?onboarding=1`) — log in first, because the login page drops the parameter. This works however many agents you already have: completed steps show as done, a step you skipped earlier is offered again, and the sequence only ever opens by itself on a fresh install. Everything the steps touch also lives in Settings — the admin sign-in email under **General**, Claude and the other keys under **Integrations**, usage sharing under **General** — so you never need the sequence to finish configuration. See [Quick Start → Guided Onboarding](../getting-started/quick-start.md#guided-onboarding-first-run).

## Where did the Getting started checklist go?

It is a small floating card in the Dashboard's bottom-left corner, off the Dashboard body. (The left **Systems** sidebar that used to hold it is gone; the system views are now a dropdown in the Dashboard toolbar.) Its header shows your progress and collapses the list, and it refreshes whenever you return to the Dashboard. It also disappears once every milestone is done, or for good after **Don't show this again**, which cannot be undone. The checklist appears only on instances with the matching enterprise entitlement. See [Setup → Your First Dashboard](../getting-started/setup.md#your-first-dashboard).

## How do I log in to Trinity?

There are two methods. Admin login: enter the username `admin` (or `ADMIN_USERNAME`) or the admin's registered email, plus the password from `.env` — you bind an email in the **Sign-in email** step of first-run setup or under **Settings → General → Admin sign-in email**, confirming it with a code mailed to that address (an admin created in the browser at `/setup` already has one). Email login (passwordless): enter your email address, receive a 6-digit verification code, and submit it — this requires a configured email service and your address must be on the whitelist under **Settings → Access → Email Whitelist**. Password login is rate-limited: five failed attempts on one account within 15 minutes lock it until the window passes. See [Setup](../getting-started/setup.md).

## What is the email whitelist?

The email whitelist controls which email addresses can log in via the passwordless email-code flow. The admin manages it under **Settings → Access → Email Whitelist**. A whitelisted user who signs up receives the default role recorded on their whitelist entry — `user` unless the admin set another `default_role` when adding the address through the API (the Settings form always adds at `user`) — so promote them to `creator` from **Settings → Access → User Management** if they should create their own agents. See [Roles and Permissions](../getting-started/roles-and-permissions.md).

## Why can't my teammate log in with their email?

Two common reasons: their address isn't on the email whitelist, or no email service is configured so verification codes can't be delivered. Ask your admin to add the address under **Settings → Access → Email Whitelist**, and to add an email provider key under **Settings → Integrations** (or set `EMAIL_PROVIDER` in `.env` to a real provider). Without email service configuration, only admin password login is available. See [Platform Keys](../credentials/platform-keys.md#email-provider-resend).


## Why didn't I receive my 6-digit login code?

The default email provider is `console`, which is meant for development — it sends nothing and logs each mail's recipient and subject, not its body, so the code is not in the log. On a development machine, set `EMAIL_CONSOLE_LOG_BODY=true` in `.env` (it is passed through by `docker-compose.yml` only) to print the body as well. For real delivery, add a Resend key and a sender address under Settings > Integrations — no `.env` edit needed ([Platform Keys](../credentials/platform-keys.md#email-provider-resend)) — or set `EMAIL_PROVIDER` in `.env` to `smtp`, `sendgrid`, or `resend` and fill in the matching credentials. Also confirm your address is on the whitelist, since codes only go to allowed emails. If the login page says *Too many sign-in code requests. Try again in 10 minutes.*, the address has used its budget of 3 code requests in 10 minutes and no email was sent; wait out the window and ask again. See [Setup](../getting-started/setup.md).

## Why does the login page say no email provider is configured?

Because this install cannot send email, so no code was sent. After you enter an address, the code step shows *No email provider is configured on this install, so no email was sent* whenever the email provider is `console` (the default when first-run setup skipped the email key) or a real provider is missing what it needs — its API key, or the SMTP host, user and password. The notice is the same for every address, since the request never reveals whether an address is allowed to sign in. Add an email provider key under **Settings → Integrations**, or set `EMAIL_PROVIDER` and its credentials in `.env`, and the page goes back to "We sent a code". See [Platform Keys](../credentials/platform-keys.md#email-provider-resend).

## I requested a login code on localhost and nothing arrived — am I locked out?

No. With no email provider configured — the default when first-run setup skipped the email key — Trinity sends no email, and the login page says so instead of "We sent a code". The code is not written anywhere you can read, so choose **Admin Login** and sign in with the admin password from your `.env`. (A development machine can print codes to the backend log: set `EMAIL_CONSOLE_LOG_BODY=true` in `.env` (it is passed through by `docker-compose.yml` only), then read the `EMAIL (console mode)` block with `docker compose logs backend`. The login page names the log only when that is on.) To get real emails, add an email provider key under **Settings → Integrations**. See [Platform Keys](../credentials/platform-keys.md#email-provider-resend).

## Why does nothing load when I open http://localhost?

First check that Docker is actually running — Trinity can't start without it. If Docker is up, another process may already hold port 80, which the frontend binds by default; add `FRONTEND_PORT=8090` (or any free port) to `.env`, restart with `./scripts/deploy/start.sh`, and open `http://localhost:8090` instead. See [Deploying Trinity](../guides/deploying-trinity.md).

## Where do I find the web UI, the API, and the interactive API docs?

The web UI is at http://localhost, the backend API with interactive Swagger docs is at http://localhost:8000/docs, and the MCP server is at http://localhost:8080/mcp. Local and production deployments use the same ports; on a server install the production frontend also proxies `/mcp`, so MCP is reachable at the web UI's own hostname (`https://trinity.your-domain.com/mcp`). Clients outside the Trinity server — Claude Code on your laptop included — are refused until an admin turns on **External MCP access** under Settings → MCP Keys; a fresh install starts with it off. See [Setup](../getting-started/setup.md) and [MCP Server](../integrations/mcp-server.md#external-mcp-access).

## How is the web UI organized?

The top navigation has five entries. **Dashboard** is the fleet, in three interchangeable views — Timeline, Grid, and List — with `v` to cycle the view and `/` to type-filter by name; there is no separate Agents page (`/agents` redirects to the Dashboard's List mode). **Library** holds everything installable: agent templates, systems, and the shared skills library. **Operations** is the operator queue, notifications, health, and executions. **Settings** holds platform configuration. **Workspace** is the chat app — one continuous conversation per agent — and opens in its own browser tab so the console page you were on stays put. Clicking an agent opens its detail page, whose header has **Start/Stop**, **Autonomy**, the bound GitHub repository, the agent's tags and a small context-window ring; there is no browser terminal tab — shell access is by SSH. On a narrow window, top navigation links that do not fit move into a counted **N more** menu, and Settings and Operations tabs into a **More** menu, instead of scrolling out of sight. See [Using Trinity](../guides/using-trinity.md).

## How do I create my first agent?

On a fresh install, use the **Your first agent** step of first-run setup, which comes right after **Connect a model** so the agent can actually think. **Show me** (**Watch cornelius work**) opens a seeded agent's chat before you build anything (offered once Claude is connected); **Make me one** asks one question — pick what the agent should do (**Research a market or topic**, **Advise on strategy**, **Write content & reports**, **Start from scratch**) — and opens the real Create Agent form with the matching starter template pre-selected; **Done** at the end of the sequence opens that agent's chat. The step counts as done once you own an agent Trinity did not seed, and you can come back to it any time with `?onboarding=1` or **Settings → General → First-run setup**. You can also do it manually: click **Create Agent** in the Dashboard header (present in every view — Timeline, Grid and List), choose a source (a starter template, a registered GitHub template, any GitHub repository, or a blank agent), enter a lowercase slug, and click **Create Agent** — Trinity clones the template, builds the container, and starts the agent. On an install with no agents at all, the Dashboard's empty state shows a **Get started** button that opens the same form. See [Quick Start](../getting-started/quick-start.md).

## I'm starting a new organisation on Trinity. Which agents should I build first, and how many?

Start with one, not an org chart. Pick the job that hurts most today (marketing content, research, a weekly report), build a single agent for it, and run it until you understand how it works, what it needs and where it gets stuck. Add the next agent when a real need appears, and connect agents to each other only once each one does its own job well. The Library's starter templates, the seeded agents and the `create-agent` wizards in the abilities marketplace are starting points you can adjust instead of writing from scratch. See [Creating Agents](../agents/creating-agents.md) and the [create-agent plugin](../abilities/create-agent-plugin.md).

## Which agents come with a fresh install, and can I delete them?

A truly fresh install creates two agents so you land on something working without configuring a template: the **Company Brain** (`cornelius`), a ready-to-use second-brain agent cloned pull-only from its public template, with the Brain Orb (a self-rendering 3D knowledge graph on its **Brain** tab) enabled, and a **Chief of Staff** (`corbin`), created the same way from its own public template. They arrive organized: both carry the `dept-headquarters` tag, the Company Brain carries `reports-to-corbin`, and the Chief of Staff may call the Company Brain. Seeding runs once only: an install that already has agents gets none, an upgrade never adds an agent to an existing install, and deleting a seeded agent does not re-create it. The three-agent `acme` example team (`acme-scout`, `acme-sage`, `acme-scribe`) that earlier versions also deployed is now opt-in: set `TRINITY_DEFAULT_SYSTEM_MANIFEST=bundled` in `.env` before the first start, or a file path to deploy your own manifest. The seeded agents cannot think until you add a model credential — the **Connect Claude** step of first-run setup, or an Anthropic API key or a Claude subscription under **Settings → Integrations**; the first credential you add is connected to every agent that has never run. See [Setup → Your Starter Fleet](../getting-started/setup.md#your-starter-fleet).

## Where do I find things in Settings?

Settings is tabbed; every authenticated user sees **MCP Keys**, admins see all of them. **General** holds **First-run setup** (re-run the guided sequence), **Usage sharing** (opt-in telemetry), **Security & product updates**, the admin sign-in email, platform options and feature flags, proactive message limits, Brain Orb, voice, and build info. **Access** is the email whitelist, user management and roles, and the SSH Access toggle. **Integrations** is API keys, Slack, OAuth credentials, and Claude subscriptions. **Agents** holds GitHub templates, the template registry, skills-library sources, quotas, and automation defaults. **Retention** sets how long executions, logs, health checks, metric points, and soft-deleted records are kept, plus the **Workspace sessions** policy and **Room budgets**. Further tabs appear only when the corresponding capability is enabled on your installation. See [Using Trinity → Settings](../guides/using-trinity.md#settings).

## Trinity asked me to opt in to "Security & product updates" — what is that, and is it the same as usage sharing?

No, they are two separate, independent opt-ins, both off by default. **Security & product updates** (Settings → General) is an identified contact form — email required, company, name, role, and use case optional — that sends exactly the previewed submission, at most once per install, so the Trinity team can reach you about security notices and major releases; nothing leaves the box unless you click **Opt in & submit** (an install claimed in the browser asks the same question on the `/setup` form, and ticking it there is the same once-per-install submission). **Usage sharing** (also Settings → General, and the last step of first-run setup) is anonymous: coarse aggregates keyed by a random share id, with a preview of the exact payload before you consent, and reversible. Air-gapped or privacy-strict installs disable the contact form with `OPERATOR_INTAKE_ENABLED=false`, and `DO_NOT_TRACK=1` turns off both, along with the help widget's bug reports and docs Q&A, so the instance makes no request to a vendor-operated host. See [Setup](../getting-started/setup.md) and [Telemetry](../operations/telemetry.md).

## Why does the Sign-in email step ask me for a code?

Signing in by email finds your account by its address, so Trinity binds an address only after you prove you own the mailbox. Enter the email, and Trinity mails a 6-digit code to it; the code is valid for 10 minutes and you can request at most three in that time. Each address belongs to one account, so an email another account already uses is refused. One exception: while the email provider is still `console` (codes only reach the server log), the admin can bind an address without a code — any other user is told email verification is not available yet. See [Setup → Your First Dashboard](../getting-started/setup.md#your-first-dashboard).

## Why does my new server ask for an EC2 instance ID before I can create the admin?

An AWS install created without a password uses an instance-ID claim. The installer stores the server's EC2 instance ID, and `/setup` creates the admin only for someone who types the same ID, so a stranger who finds the IP address cannot claim the server. Find the ID in the AWS console under **EC2 → Instances** (it starts with `i-`). A wrong ID gets the same answer every time, and repeated guesses are rate-limited like failed logins. To skip the claim, supply `ADMIN_PASSWORD` when you install. See [Setup → The first-run form](../getting-started/setup.md#the-first-run-form-installs-with-no-admin-only).

## Where does the `trinity-system` agent come from?

It is the system agent, a platform orchestrator Trinity deploys for you. It is deployed when the backend starts. On an install whose admin is created in the browser at `/setup`, it is deployed right after that account exists, because the admin owns it; the first-run agents are seeded right after. You do not create it yourself. If its Trinity access key is missing or no longer recognised, an admin restarts it with `POST /api/system-agent/restart`, which issues a new one. See [Overview](../getting-started/overview.md).

## Which database does a new install use?

Every install starts on a bundled PostgreSQL. SQLite reached end-of-support on 2026-09-01, and an existing SQLite install refuses to start until you copy its data. See [Setup → Prerequisites](../getting-started/setup.md#prerequisites) and the [Deployment FAQ](deployment-and-upgrades.md).

## What is a template?

A template is a GitHub repository or local directory that defines an agent's initial configuration — its instructions (CLAUDE.md), metadata (template.yaml), MCP tool configuration, and credential declarations. When you create an agent, Trinity copies the template files into the agent's workspace and reports any declared credentials as "missing" until you configure them. See [Creating Agents](../agents/creating-agents.md).

## Is Trinity free to use?

Yes. Trinity is licensed under the Apache License 2.0 — free for any use, commercial included, with an explicit patent grant. You can run it on your own hardware or on any cloud provider's servers. See the [LICENSE](https://github.com/abilityai/trinity/blob/main/LICENSE) file in the repository.

## Are some features only available in an enterprise edition?

Trinity is open-core: the open-source platform in the public repository is complete and fully functional on its own. Customers with an enterprise agreement additionally get access to a private companion repository that mounts as an optional module and unlocks extra capabilities under a separate commercial license; in the UI, those surfaces simply say they require an entitlement. You can check what your instance is running via `GET /api/version`, which reports `edition` (`oss` or `enterprise`) and the list of registered enterprise features — an empty list is normal for open-source installs. See [Enterprise Modules](../../ENTERPRISE.md).

## When do I need the enterprise edition?

Start on the open-source edition, which is complete on its own. An enterprise agreement becomes relevant once your organisation has requirements the open-source build does not cover, typically compliance or governance needs. In the UI, those surfaces say they require an entitlement. Talk to the Trinity team about what an agreement includes. This FAQ doesn't list the modules and doesn't cover pricing. `GET /api/version` shows which edition your instance runs. See [Enterprise Modules](../../ENTERPRISE.md).

## Where can I get help if I'm stuck?

Ask the docs Q&A bot from the repo with `./scripts/ask-trinity.sh "your question"`, or use the floating Help widget inside the UI, which lets you ask questions, report bugs, request features, and send private feedback. You can also open GitHub Issues or Discussions, and watch workshops, demos, and deep-dives in the [video library](../videos.md). See [Getting Help](../getting-started/help.md).
