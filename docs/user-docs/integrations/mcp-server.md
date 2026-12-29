# MCP Server

Trinity's MCP server exposes 228 tools across 44 modules for agent orchestration via the Model Context Protocol, enabling programmatic control from Claude Code, other MCP clients, or agent-to-agent communication. 222 of them are the operator tool set; four consumption-only tools are visible only to connector keys, and two sign-in tools are registered only when inline email auth is enabled. A few operator tools are enterprise-gated and return `"disabled"` (or a `not available` result) where not entitled.

> 📺 **Watch:** [From Zero to Deployed AI Agent — MCP setup](https://youtu.be/-TSZyekDS6o) *(Apr 2026)* · [all videos](../videos.md)

## Concepts

- **Model Context Protocol (MCP)** — An open standard for tool-based AI integrations. Trinity implements an MCP server that exposes agent management as callable tools.
- **FastMCP** — The server framework used, with Streamable HTTP transport on port 8080.
- **API Keys** — Authentication mechanism for MCP access. Keys are generated under **Settings → MCP Keys** and sent via `Authorization: Bearer` header.
- **Agent-Scoped Keys** — Keys Trinity mints for each agent automatically (its **Trinity access key**, visible under the agent's **Settings › Integrations**) so the agent can call the platform as itself. You do not create these by hand; the keys you create yourself are `user`-scoped, `ops`, or `portal_delegate` — see [Authentication](../api-reference/authentication.md#mcp-key-scopes).

## How It Works

### Authentication

![MCP API Keys page showing auto-generated agent keys with usage stats and connection snippet](../../screenshots/mcp-api-keys.png)

1. Go to **Settings → MCP Keys**.
2. Click **Create API Key**, name it, and choose a **Key scope** — **Standard** for your own use, or one of the bounded scopes.
3. Copy the generated key (prefixed `trinity_mcp_*`).
4. Use the key as a Bearer token in the `Authorization` header.

#### Signing in with your Trinity account

Where your instance offers it, an app such as Claude, Claude Code, VS Code or Cursor can connect with no key. Add the address the agent's owner gave you, which ends in `/mcp`. The app opens a Trinity page in the browser; sign in there and allow the app.

You then have four tools: list an agent's skills, run a skill, ask, and read the result of a long run. They work on the agents you can already use in Trinity whose connector is on. With one such agent you do not have to name it; with several, say which one.

You get these tools on an agent you own, on one shared with your email address, and on every agent if you are an administrator. Being seated on an agent without a share gives none, as in the web app. On a Gemini CLI, Codex or OpenCode agent a share alone is not enough: the agent refuses the messages of a person it is only shared with, and **Share this address** says so. Its owner and admins are not refused.

As an owner, open the agent's **Settings → Integrations → MCP Connector**, turn **Connector on** and copy the address under **Share this address**. Nobody gains access by having the address: the agent has to be shared with them. **Off** stops everybody, signed in or with a connector key.

On an OpenCode agent a connector key does not work, not even the owner's own: OpenCode refuses every conversation that comes through a key. The panel says so and does not offer to make one (**Generate connector key** and **Regenerate** are disabled; **Revoke** still removes a key made earlier). The owner and admins reach such an agent from an outside app as themselves: by signing in, or with their own MCP API key. Somebody the agent is only shared with is refused there. Whoever still uses a key on such an agent is told that it does not take conversations through a key, and that its owner or an admin connects with their own account instead.

Sign-in needs external MCP access to be on and an `https` address. If the panel shows no **Share this address**, your instance does not offer sign-in; use a key.

#### Signing in with an email code instead of a key

Where the sign-in above is offered, it replaces this one at the same address.

If your admin has enabled inline authentication, you can connect with **no API key at all** and sign in from inside your MCP client:

1. Connect with a keyless connector configuration.
2. Call `request_login(email)` — a 6-digit code is emailed to you.
3. Call `verify_login(code)`.

You can then use the exposed skills of every agent shared with that email. This mirrors the `/login` flow that Telegram and WhatsApp already use.

Your conversations through a keyless connection are treated as your account's: if you own the agent or are an admin, the agent works for you as it does in your own chats; if the agent is shared with you, you are a shared person — the agent runs no commands for you, sets up no schedules or reminders, and a Gemini, Codex or OpenCode agent refuses your message. (Before, every keyless caller was a visitor, and shared callers could have playbooks run commands while the agent's visitor switch was on.)

Two things to know: the login binds a **session**, not a key — nothing is written to disk and you are never handed a `trinity_mcp_*` token. And MCP sessions are per-connection, so restarting your client means logging in again.

Inline authentication is **off by default** (`MCP_INLINE_AUTH_ENABLED`). Operators enabling it should set `INTERNAL_API_SECRET` explicitly rather than relying on its fallback.

### Connecting from Claude Code

Add Trinity as an MCP server in your Claude Code configuration:

```json
{
  "mcpServers": {
    "trinity": {
      "type": "http",
      "url": "http://localhost:8080/mcp",
      "headers": {
        "Authorization": "Bearer <your-api-key>"
      }
    }
  }
}
```

#### Which URL to use

- **Local install:** `http://localhost:8080/mcp` — the MCP server's own published port. On a fresh install that port is published on `127.0.0.1` only, so it answers on the Trinity host itself.
- **Production install behind the frontend (nginx):** `https://your-domain.com/mcp`. The frontend proxies `/mcp` to the MCP server, so an install that exposes only ports 80/443 (a firewalled host, a one-click cloud image) still serves MCP without opening port 8080.

Either URL answers an outside client only while **External MCP access** is on — see below. A fresh install, local development included, starts with it off: turn it on once before Claude Code on your laptop connects.

The URL Trinity advertises — in the MCP Keys page's connection snippet and in an exposed agent's **Copy connection config** — is auto-detected from the request. A request that came through a proxy (the bundled frontend always sends `X-Forwarded-Proto`; a Cloudflare Tunnel does too) gets `<origin>/mcp`, with no `:8080`, whatever the scheme — the frontend serves `/mcp` on the same origin. A request that reached the backend directly gets the raw port: `http://127.0.0.1:8080/mcp` when `MCP_BIND_ADDRESS` is set (the port answers only on that address), otherwise `http://<host>:8080/mcp`. If you run your own proxy, configure it to send `X-Forwarded-Proto` (see [Public Access](../guides/deploying/public-access.md#tls-is-terminated-outside-trinity)). When the detected URL is still wrong, an admin sets the real one under **Settings → MCP Keys → MCP Server URL** (it must end in `/mcp`); `Auto-detect` there shows what would be advertised otherwise.

### Connect my computer

The quickest way to connect the coding agent on your own computer (Claude Code or any agent with a shell). No key to copy and no plugin needed.

1. In Trinity, open **Settings → MCP Keys** and press **Connect my computer**.
2. Copy the line the dialog shows and paste it into your coding agent. The line holds a one-time code and points the agent to this instance's instructions (`/api/mcp/connect/instructions`).
3. The agent runs one script that trades the code for a key, saves it in its own MCP settings (file mode `0600`) and prints only `connected`. It never shows you the key. In Claude Code, restart it or run `/mcp` to load the Trinity tools.

**What it creates.** One MCP key of the **Standard** (`user`) scope. It belongs to **you, the person who pressed the button**, acts with your role, and is named after the computer. It shows in your key list under **Settings → MCP Keys**. Connecting the same computer again makes a new key and leaves the old one.

**Revoking it.** Open **Settings → MCP Keys**, find the key named after the computer, and revoke it. The agent on that computer is refused from its next call. Nothing else is affected.

**The code.** It works once, within 10 minutes, and only on the instance that issued it. Pressing **Get a new code** replaces the previous one. Signing out of the browser session that issued it ends it too.

The dialog explains what stands in the way, before it offers a line:

- **Outside access is off.** An admin turns on External MCP access (below); anyone else asks an admin.
- **Your account cannot connect its own computer yet.** Workspace-only accounts cannot.
- **A private instance.** Your computer needs Tailscale on and signed in to your network.

If the agent reports a refusal:

| Refusal | Meaning |
|---|---|
| `connect_code_expired` / `connect_code_used` / `connect_code_replaced` / `connect_code_unknown` | The code no longer works. Press **Get a new code** and paste the new line. |
| `connect_code_revoked` | The session that issued the code was signed out, or your account changed. Sign in and press the button again. |
| `connect_code_other_instance` | The code came from a different Trinity. |
| `connect_code_malformed` | The code was cut or mistyped. Copy the whole line again. |
| `computer_name_invalid` | The computer name is empty, too long, or has a character not allowed. |
| `external_mcp_access_off` | Outside access is off; an admin turns it on. |
| `connect_rate_limited` | Too many tries; wait a few minutes. |
| `connect_unavailable` / `connect_failed` | Try again shortly with a new code. |

### External MCP Access

**External MCP access** decides whether clients outside the Trinity server may reach `/mcp` at all. It is off on a fresh install. Agents running on the instance are never affected: they connect to the MCP server over the Docker network and keep working whatever the switch says.

- **The switch:** **Settings → MCP Keys → External MCP access** (admins). Everyone else sees the current state on the same page. While it is off, the page shows a notice in place of the connection snippet, and an exposed agent's **Copy connection config** is disabled with the reason.
- **Precedence:** a value saved in Settings wins, on or off. With nothing saved, `MCP_EXTERNAL_ACCESS=true` in the environment turns it on. Otherwise it is off. The page says which of the three is in effect, and **Clear** removes the saved value so the environment or the default decides again.
- **Upgrades:** an install that already had users when it upgraded keeps external MCP access on — the upgrade saves that value for it once. Only new installs start off.

**Who counts as outside.** The MCP server looks at where each connection comes from. Loopback inside its container and agents on the agent network are inside. Everything else is outside — the bundled web frontend's `/mcp`, a Cloudflare Tunnel, a reverse proxy on the host (Caddy included), and any client using the published port, even from the Trinity host itself. An HTTP request that came through Cloudflare also counts as outside, whatever address it reaches the MCP server from: the server recognises it by the headers Cloudflare adds (`CF-Connecting-IP`, `Cf-Ray`, `CDN-Loop`). So a tunnel route that points at the MCP server under the wrong name is refused while the switch is off, not served, and the MCP server's log says so, once per address for the first 8 addresses after each start (`docker logs trinity-mcp-server 2>&1 | grep 'Cloudflare header'`). Any route that carries no Cloudflare headers, such as a raw TCP route through a tunnel, is not recognised: give the MCP server an HTTP route only. The only ways in from outside are the frontend's `/mcp` and the published `:8080` port, and the switch covers both. Docker daemons with IPv6 enabled are not supported by this check: their peers read as outside.

**What a refused client sees.** Every request on the MCP port — `/mcp` in any spelling, the legacy `/sse` + `/messages` transport, any other path — is answered with a JSON-RPC error rather than a dropped connection, except `DELETE /mcp` (so a client can still close its session) and the `/health` probe:

| Status | `X-Trinity-Refusal` | Meaning | What to do |
|--------|---------------------|---------|------------|
| `403` | `external_mcp_access_off` | External MCP access is off on this instance | An admin turns it on under **Settings → MCP Keys** |
| `503` (with `Retry-After: 5`) | `external_mcp_access_unverified` | The MCP server could not get the setting from the backend yet — it is still starting, or `INTERNAL_API_SECRET` is not set | Retry shortly; if it persists, check the backend and that `INTERNAL_API_SECRET` is set |

The JSON-RPC error code is `-32003` for both. Only `GET` or `HEAD /health` (the container's own health probe) and `DELETE /mcp` are ever let through while the switch is off; there is no path or transport on the port that bypasses it.

**The published port — `MCP_BIND_ADDRESS`.** This `.env` key is the interface the MCP server's `:8080` port is published on. Fresh installs set `127.0.0.1`, so the port answers only on the Trinity host and outside clients use the frontend's `/mcp`. An upgraded `.env` that does not carry the key keeps publishing on every interface, as before. Empty means every interface. The key is read when the containers are created, so change it in `.env` and recreate the stack.

### Tool Categories

| Module | Tools | Description |
|--------|-------|-------------|
| `agents.ts` | 27 | Agent lifecycle (including `list_deleted_agents` and `recover_agent`, which bring back a deleted agent the instance still holds: an administrator's, hidden from agent sessions), the runtimes a new agent can be created on (`list_runtimes`), credentials, SSH, local deploy, GitHub sync, per-agent PAT (`get_agent_github_pat_status`, `set_agent_github_pat`), runtime-data export/import, compatibility report, `get_agent_info` (an agent's template metadata and capabilities) and `list_templates` (the template IDs `create_agent` accepts). `get_agent_run_limits` reads an agent's run limits (turns for a task, turns for a chat, time limit), where each came from, and whether its runtime enforces turn limits (Gemini and Codex do not); `set_agent_run_limits` changes only the limits you name, never below the platform default of 200 turns (a lower value is raised to 200 and the answer says so), and applies on the agent's next restart: a person's, shown only to your own user-scoped key. `create_agent` can fork a template into a repository you own (`import_intent: "fork"` with a `fork_to_own` block) — never a token argument. The fork spends your saved personal GitHub token only from a signed-in session, so over MCP it is refused `FORK_PAT_REQUIRED` for every key; create the fork in the web UI. `list_agents`, `get_agent` and `get_agent_info` return each agent's `kind` (`agent` or `deployment`, `null` when unknown) `rename_agent`, `initialize_github_sync`, `set_agent_github_pat`, `inject_credentials` and `export_credentials` are a person's: shown only to your own user-scoped key. `import_credentials` takes a signed-in session and is shown to no key; `get_credential_encryption_key` is shown to user-scoped and system-scoped keys, and the backend admits an administrator only |
| `chat.ts` | 4 | `chat_with_agent`, `get_chat_history`, `get_agent_logs`, `fan_out` — chat and parallel dispatch, all gateway-timeout safe |
| `executions.ts` | 6 | `list_recent_executions`, `get_execution_result`, `get_fan_out_result`, `get_agent_activity_summary`, `search_executions`, `cancel_execution` — execution queries, polling for async tasks and fan-out batches, activity monitoring; `cancel_execution` ends one run (a queued one is withdrawn) and reads it back, while the agent keeps running — an agent key ends runs only on itself or an agent it spawned; `search_executions` needs a matching entitlement and is never offered to agent keys |
| `schedules.ts` | 10 | Schedule CRUD (including retries, post-run validation and Workspace delivery) and execution history; every schedule answer says whether it will fire (`will_fire`, `held_by`, `will_fire_reason`). `get_agent_autonomy` / `set_agent_autonomy` read and set the agent's autonomy switch, the master gate for its schedules (setting it is for the owner or an admin, as a person) |
| `skills.ts` | 14 | Skill management and assignment (including skill sets: `list_skill_sets`, `unassign_skill_set`), the per-agent skill gate map (`list_skill_gates`, `set_skill_gate`, `clear_skill_gate` — see [Approvals](../automation/approvals.md#gated-skill-approvals)), plus the skill-runner tools `run_skill` and `list_runnable_skills` (enterprise-gated — return `"disabled"` in community builds) |
| `skill_sources.ts` | 6 | Skills-library source management — `list_skill_sources`, `register_skill_source` (idempotent on the repository URL), `update_skill_source`, `delete_skill_source`, `sync_skill_source`, `sync_skill_library`. Admin only: shown to user-scoped and system-scoped keys, never to agent-scoped or connector keys; the backend admits an administrator only |
| `tags.ts` | 5 | Agent tagging |
| `systems.ts` | 6 | `deploy_system`, `list_systems`, `restart_system`, `get_system_manifest`, `teardown_system` (needs a matching entitlement; previews by default), `apply_system` (reconciles a live instance to a manifest; previews by default; a person's key only) — see [System Manifest](../collaboration/system-manifest.md) |
| `subscriptions.ts` | 6 | Subscription management. `assign_subscription` takes a signed-in session and is shown to no key; `clear_agent_subscription` is shown only to your own user-scoped key |
| `monitoring.ts` | 4 | `get_fleet_health`, `get_fleet_sync_audit`, `get_agent_health`, `trigger_health_check` — fleet health, git sync health, and the fleet sync audit (see [Monitoring](../operations/monitoring.md)) |
| `metrics.ts` | 4 | `record_metrics`, `get_metrics`, `get_objectives`, `refresh_metric_definitions` — the calling agent's declared business metrics and objectives (see [Dynamic Dashboards](../advanced/dynamic-dashboards.md#declared-metrics)) |
| `nevermined.ts` | 6 | Payment configuration, payment history, agent spending and delegation revocation. `configure_nevermined` takes a signed-in session and is shown to no key; `toggle_nevermined` and `revoke_agent_delegation` are shown only to your own user-scoped key |
| `notifications.ts` | 1 | `send_notification` — agent-to-platform notifications (`alert`, `info`, `status`, `completion`, `question`) |
| `events.ts` | 4 | Agent event pub/sub |
| `docs.ts` | 2 | `get_agent_requirements`, `ask_trinity` — agent documentation and grounded Q&A about Trinity |
| `channels.ts` | 2 | Channel group discovery + proactive group messaging (Telegram and Slack) |
| `messages.ts` | 1 | `send_message` — proactive message to a person, addressed by role; `to: role:<id>` also reaches an agent that holds the role's seat |
| `voice.ts` | 1 | `send_voice_reply` — speak one reply of the current channel turn as a voice note (see [Voice Replies](../advanced/voice-replies.md)) |
| `files.ts` | 1 | `share_file` — publish file to a signed download URL |
| `memory.ts` | 2 | `write_user_memory` — per-user memory blob, isolated server-side; `search_memory` — search the agent's retrieval memory on demand |
| `decisions.ts` | 3 | `record_decision`, `list_seat_decisions` — record why something was approved, deferred or killed for the seat an agent serves, and read that seat's standing decisions back; `get_autonomy` — what this companion may do unprompted for that seat, and why not where it may not |
| `loops.ts` | 3 | `run_agent_loop`, `get_loop_status`, `stop_loop` — sequential bounded task loops |
| `voip.ts` | 1 | `call_user` — outbound phone call (flag-gated, requires a per-agent voice binding) |
| `operator_queue.ts` | 7 | `list_operator_queue`, `get_operator_queue_item`, `respond_to_operator_queue`, `get_my_ask`, `ask_operator`, `withdraw_ask`, `ask_for_credential` — read and resolve Operating Room queue items; an agent raises its own asks, reads them back, and withdraws one that no longer needs an answer; `ask_for_credential` asks the agent's primary contact (or its owner) for a secret by name, which they type into a masked field in their Workspace. `respond_to_operator_queue` is shown only to your own user-scoped key, because only a person answers an item |
| `reminders.ts` | 3 | `set_reminder`, `list_reminders`, `cancel_reminder` — durable one-shot deferred self-triggers |
| `rooms.ts` | 5 | `create_room`, `list_rooms`, `read_room`, `post_to_room`, `close_room` — multi-agent rooms (see [Rooms](../collaboration/rooms.md)). `close_room` is shown only to your own user-scoped key, because only a person moderates a room |
| `canvas.ts` | 5 | `set_canvas`, `patch_canvas`, `get_canvas`, `list_canvases`, `clear_canvas` — the agent's durable render surface in the Workspace (see [Agent Canvas](../agents/agent-canvas.md)) |
| `git.ts` | 6 | Deterministic git operations — status, sync, log, pull, sync-state, and the destructive reset-to-main recovery |
| `pipelines.ts` | 2 | Read-only introspection of an agent's self-published pipelines |
| `declared_workflows.ts` | 25 | A workflow is an ordered run through named stations that a person declares once; each station is one agent running one playbook, with typed inputs and typed outputs. Platform-run workflows a person declares, where an edition module provides them (otherwise `not available`): `list_declared_workflows`, `get_declared_workflow`, `list_workflow_runs`, `get_workflow_run`, `get_workflow_catalog`, `get_workflow_form`, `check_workflow` (the create-and-change form's reads, person-only), `list_workflow_waiting` (what waits on a person, oldest first with its age; your own user key, or an agent key for workflows it is a station of), `get_workflow_measures` (a workflow's typical time, slowest 1 in 10, right first time, per-step time, wait and AI cost over 1 to 365 days, optionally one version); `declare_workflow`, `save_workflow_version`, `approve_workflow_station`, `reject_workflow_station`, `withdraw_workflow_station`, `start_workflow_run`, `pause_workflow`, `resume_workflow`, `archive_workflow`, `restore_workflow` (archive, never delete: the schedule stops and runs and history stay; a restore comes back paused), `cancel_workflow_run`, `retry_workflow_step`, `approve_workflow_step`, `reject_workflow_step` (an approval step, by a person seated in its role), `set_workflow_limits` (open runs, runs waiting on an approval, starts per hour or day) (a person's: shown only to your own user-scoped key; `pause_workflow` takes `live_steps`: `finish`, the default, or `end_now`); `record_workflow_step_output` (the step's own agent key, inside the step's turn). Who can start a run: the workflow's owner, its stop owner and admins, and the agents a person names on it as ones that may start it; such an agent sees `start_workflow_run` with its own key and starts a run only in its owner's own turn (refused by name otherwise: `agent_not_a_starter`, `agent_turn_not_owner`, `chain_too_deep`, and `workflow_archived` on an archived workflow), and the run records the agent as its starter. A run step is never re-sent by the platform |
| `reports.ts` | 3 | `report`, `list_reports`, `get_report` — publish a structured report and read reports back (see [Agent Reports](../operations/agent-reports.md)) |
| `a2a.ts` | 7 | A2A management plane — per-agent exposure and card and the inbound allow-list (entitlement-gated), plus the outbound endpoint registry `register_a2a_endpoint` / `list_a2a_endpoints` / `remove_a2a_endpoint` (every edition; admin, human-only); `register_a2a_endpoint` takes `auth_scheme` (`bearer`, the default, or `aauth`). See [A2A Protocol](a2a-protocol.md) |
| `aauth.ts` | 2 | `request_person_token`, `call_aauth_resource` — prototype AAuth legs (person-token binding, allow-listed resource calls); always registered, agent-scoped key only, answer `aauth_disabled: true` while the AAuth or prototype switch is off. See [A2A Protocol](a2a-protocol.md#prototypes-acting-for-the-owner-and-calling-aauth-resources) |
| `a2a_call.ts` | 2 | `call_a2a_agent`, `get_a2a_task` — task a registered external A2A agent by endpoint name and poll it |
| `credential_vault.ts` | 2 | `list_available_credentials`, `fetch_credential` — pull a granted vault credential by name at runtime (see [Credential Management](../credentials/credential-management.md#credential-vault)) |
| `projects.ts` | 23 | Tools for agents and people working on Workspace projects (enterprise-gated; where unavailable they return a result that says so) |
| `platform_files.ts` | 4 | `list_platform_files`, `read_platform_file`, `write_platform_file`, `remove_platform_file` — list, read, write and remove text files in a file space the calling agent works in (enterprise-gated; where unavailable they return a result that says so) |
| `assignments.ts` | 1 | `get_agent_assignments` — read who an agent works for (read-only; degrades to a not-available result where unsupported) |
| `permissions.ts` | 2 | `get_agent_permissions`, `get_agent_capability_grants` — read an agent's permission edges (the agents it may call) and its self-change permissions; read-only, granting stays in the UI. An agent key reads edges for itself, an agent it has an edge to, or one it spawned, and grants only for itself or an agent it spawned |
| `member_progress.ts` | 1 | `set_member_progress` — the member's assistant agent reports a step of the member's setup progress card; agent-scoped key, for itself only |
| `assistant.ts` | 1 | `ask_trinity_assistant` — ask the instance's built-in assistant, as its owner, to explain, build or change something; small changes run at once, big ones need the owner's daily code, and it can send Trinity's makers a bug, an idea or feedback (see [Your agent and the assistant](#your-agent-and-the-assistant)). Advertised to user-scoped keys only, and answered only for the owner's own key while the instance is private |
| `tool-finder.ts` | 2 | `find_tools`, `call_tool` — the finder an **OpenCode agent's own key** is given beside a core set of tools: search the tools it does not see by what they do, read a tool's full definition, and call it by name. A call through `call_tool` passes the same checks as a direct call. Advertised to no other key (see [OpenCode agents: core tools and the finder](#opencode-agents-core-tools-and-the-finder)) |
| `connector.ts` | 4 | `list_playbooks`, `run_playbook`, `ask`, `get_result` — the consumption-only set a **connector key** sees; operator tools stay hidden from connector keys. A run that outlasts the call answers a receipt with a `run_id`; `get_result` reads its result where the instance serves that read |
| `auth.ts` | 2 | `request_login`, `verify_login` — registered only when inline email auth is on, advertised only to keyless sessions |

### Dedicated Agent Tools (Expose via MCP)

An owner can publish an agent as its own first-class MCP tool. Under the agent's **Settings › Integrations › Programmatic access**, the **Expose via MCP** section has a toggle; when enabled, the MCP server registers a dedicated `chat_with_<slug>` tool (the slug is derived from the agent name, with a short suffix on name collisions — the resolved tool name is shown next to the toggle).

- No restart needed — the MCP server picks up the change on its next poll, and connected MCP clients see the tool appear (or disappear) within a few seconds.
- The tool behaves exactly like `chat_with_agent` with the agent name pre-filled, including idempotency and timeout handling.
- Exposure publishes the *tool*, not access: callers still need ownership or a share to actually chat with the agent.
- While exposure is on, the same panel shows **Connect an external client**: **Copy connection config** mints (or reuses) a connector-scoped key for this agent and copies a ready-to-paste `.mcp.json`. An existing key is never shown again — **Regenerate & copy** embeds a fresh one.
- **Whoever holds the connection key is a visitor.** The key is one shared secret, so Trinity cannot tell who is using it and never treats its holder as you, even when you minted it. A conversation through the key gets answers. It runs commands only while the agent's **Channel and public visitors may run commands** switch is on (off for new agents), it never sets up schedules, loops, reminders, events or event subscriptions, and it never opens the files only the owner may open. A Gemini or Codex agent answers it only while that switch is on, and an OpenCode agent refuses it whatever the switch says, as it refuses every visitor. To work with the agent with your own access, connect as yourself: with your own MCP API key, or by signing in from your MCP client. On an OpenCode agent that is the way to reach it from an outside tool, unless the agent runs on Claude Code instead. See [Agent Guardrails](../agents/agent-guardrails.md#visitors-and-the-shell).
- Each `ask` through a connector key starts a fresh conversation. To keep one conversation across several steps, connect as yourself.

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/agents/{name}/mcp-exposed` | GET | Exposure flag + the resolved `tool_name` |
| `/api/agents/{name}/mcp-exposed` | PUT | Toggle exposure (`{"enabled": true}`, owner-only) |

### Each Agent's Own MCP Key

Every agent carries its own agent-scoped key, injected into its container so it can call Trinity's MCP server. That key is what makes the agent-to-agent permission matrix apply — a container carrying a *user*-scoped key would operate with the owner's identity and bypass the matrix entirely.

**Settings › Integrations › Programmatic access › Trinity access key** surfaces this key so you can see and repair it. You never see the secret itself — only metadata and a health state:

| State | Meaning |
|-------|---------|
| `active` | Healthy and in recent use |
| `never_used` | The key exists but the agent has never authenticated with it |
| `stale` | The key hasn't been used since well before the agent's last execution — the agent is probably authenticating as something else |
| `missing` | No active agent-scoped key exists for this agent |
| `env_absent` | The container has no Trinity MCP key configured |
| `env_mismatch` | The container's key doesn't match any active key for this agent |
| `exempt` | The system agent, which uses a system-scoped key by design |

Two actions:

- **Check what the container is using** (**Re-check** afterwards) runs a one-shot probe inside the container and reports what its configuration actually contains — including whether it is carrying a foreign user key, another agent's key, or a duplicate entry. A stopped agent degrades to "unavailable" rather than erroring.
- **Regenerate key** (**Issue a key** when none exists) rotates the key: a new one is minted, delivered to the container, and the superseded keys are deleted. A running agent is rebuilt to pick it up; a stopped agent is updated in the database and stays stopped. **No plaintext is ever returned.**

Trinity also self-heals: if an agent starts with a missing or mismatched key, the start path re-mints and re-injects one automatically.

These routes are owner-only and reachable only from an interactive (browser) session — API keys of any scope are rejected, because rotating a credential should not be doable with the credential itself.

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/agents/{name}/mcp-key` | GET | Key metadata and health state (never the secret) |
| `/api/agents/{name}/mcp-key/verify` | POST | Probe the container's actual configuration |
| `/api/agents/{name}/mcp-key/regenerate` | POST | Rotate and deliver a new key |

### Sending once across runs

A recurring agent's runs are separate executions, so the next run can repeat what the last one already told someone. `send_message`, `send_group_message` (Telegram and Slack) and `call_user` take an optional `idempotency_key` — a stable name for what you are telling them, such as `gcp-ceiling-correction` (up to 200 characters: letters, digits, `_ . : / -`) — and an optional `idempotency_ttl` in seconds (60–86400, default 86400).

- Two sends with the same agent, recipient and key inside the TTL deliver once, from any run. The message text is never part of the key.
- A suppressed send returns `success: true, sent: false, suppressed_by: "idempotency_key"` with `first_sent_at` and `first_execution_id`. Record it; do not resend under a new key.
- A `409` means another run is sending the same key right now. Retry with the same key.
- Change the key when the information changes.
- A send that fails releases the key, so a retry can deliver.

Suppressed sends are written to the audit log. For a message or group message, a system row labelled **Trinity** is added to the first send's conversation. Calls without a key behave as before.

### Refused Calls

When a tool refuses a call because the caller may not reach the target agent, it returns a result rather than a transport error: `{"error": "Access denied", "reason": "..."}` (some tools also carry `success: false`). When an agent-scoped key names an agent it has no permission for, `chat_with_agent`, `fan_out` and `run_agent_loop` give the reason `Permission denied: Agent '<caller>' is not permitted to communicate with '<target>'`. Tools addressed by an id rather than an agent name — `get_loop_status` and `stop_loop` — answer a uniform `Loop '<id>' not found or not accessible` instead, so the reply never reveals whose loop it is.

Every refusal is recorded in the audit log as a refusal, not as a successful call: the `mcp_operation` entry carries `success: false`, `denied: true`, and the reason. A backend `403` that surfaces through a tool is marked `denied` too. A failure a tool *returns* rather than raises is recorded as a failure as well: `apply_system` and `teardown_system` log a refused or failed run (a `409` refusal report, a retryable `503`, a lost connection) as `success: false` with a short `error` and no `denied` flag, while the JSON you receive is unchanged. See [Audit Trail](../operations/audit-trail.md#refused-mcp-calls).

### Receipts

A **receipt** is what a chat tool returns when it has handed the work to the agent but cannot hand you the reply: an `execution_id` and a `status` of `accepted` (an async call), `queued` (the agent was at capacity, or it is a pull-mode agent, which queues every task for its workers) or `queued_timeout` (the call outlived `MCP_CHAT_TIMEOUT_MS`, default 25 s, or the platform's own wait, and the run is still going). The work is running. Read its outcome with `get_execution_result(agent_name, execution_id)` and never re-send the same message; the receipt's `message` says exactly that.

When the caller is an agent serving a Slack, Telegram or Workspace conversation, a receipt can also carry `report_back`:

- `report_back: "requested"` — when the delegated run ends, success or failure, it posts its outcome into that conversation; an informational `report_back_note` reminds the caller that this is best-effort. This is on by default for async delegation (`parallel=true, async=true`) and for a sequential call (`parallel=false`) that ends in a `queued_timeout` receipt: the platform attaches the report only at the moment it hands back the receipt, so a call that answered inline never posts a second "done".
- `report_back: "off"` with `report_back_reason: "not_armed"` — the platform could not attach a report to this run (or, when the caller named its own `execution_id`, the agent was busy and nothing ran); read the outcome with `get_execution_result`.
- A sequential call that answers inline carries no `report_back` fields; when the caller named its own `execution_id`, it says `off` / `answered_inline` — you have the reply, nothing more will be posted.
- Pass `execution_id="manual"` to turn report-back off for one call; `MCP_REPORT_BACK_ENABLED=false` on the MCP server turns it off everywhere.

`requested` means a report was attached, not a guarantee that a note lands — a conversation can refuse such notes. See [Agent Network](../collaboration/agent-network.md) for the delegation pattern.

**Connector tools.** `run_playbook` and `ask` answer the agent's reply with the run's identity: `run_id`, `agent`, `status`, `response`, `started_at`, `completed_at`, `message`. These are the fields `get_result` answers. They return a receipt with a `run_id` when a run outlasts the call, and `get_result(run_id)` reads the result where the instance serves that read. Calling the same tool again with the same arguments never starts a second run while the first is open: it returns the same receipt while the run is going, and that run's answer once it has finished. Both are marked `idempotent_replay: true`.

A run stays open this way for up to 24 hours after its receipt, until you read its result to the end or are handed its answer. So a playbook you call every day with identical arguments can be answered with yesterday's run if yesterday's receipt was never followed up. To run it again, do one of these:

- read the earlier run to its end with `get_result`, then call again;
- call again after the answer marked `idempotent_replay`: that answer closes the earlier run, and the next call starts a new one.

### Your agent and the assistant

On a private self-serve instance, your own agent can ask the instance's assistant to build and change things with `ask_trinity_assistant`, using your own key.

- **Small changes run at once.** Exactly these tools: `add_project_log_entry`, `add_project_task_note`, `ask_operator`, `assign_skill_to_agent`, `cancel_execution`, `cancel_reminder`, `create_project`, `create_project_task`, `create_room`, `link_to_project`, `patch_canvas`, `propose_project_changes`, `propose_project_plan`, `record_decision`, `record_metrics`, `recover_agent`, `refresh_metric_definitions`, `report`, `set_agent_skills`, `set_agent_tags`, `set_canvas`, `set_member_progress`, `set_project_health`, `set_project_lifecycle`, `set_skill_gate`, `start_agent`, `stop_agent`, `stop_loop`, `tag_agent`, `trigger_health_check`, `untag_agent`, `update_project_settings`, `update_project_task`, `write_user_memory`. Reading tools always run. The assistant answers "which changes need the code?" from the same list, which the instance sends it on every message.
- **Big changes wait for your code.** Every other tool that changes something waits for your code, unless it is yours alone in the browser (below). Big changes include:
  - creating, deleting or building agents;
  - any message or task to an agent, including asking it to rewrite its own instructions or files;
  - a schedule: creating one, switching one on or off, moving its time, or running it now; also setting a reminder, emitting or subscribing to an event, starting a loop, and waking a project's steward;
  - clearing a canvas, unassigning a skill set, clearing a skill gate, changing a project's members, and deciding a project's runs;
  - sending a message, or anything else that leaves the instance;
  - changing who can reach your agents;
  - pulling new code into agents, or overwriting a workspace;
  - anything that cannot be undone.

  The first big change of the day changes nothing. Trinity emails a code to your instance's admin address, with the subject **"Approve big changes by your agent"**. The code is eight letters, like `ABCD-EFGH`, and works once, for 15 minutes. Give it to your agent: it passes the code in the `code` field, and the change it asked for runs exactly as asked. After that, big changes by that key need no code for 24 hours.

  The email names the agent a change is about, when there is one. It never names a design, and it never carries six or more digits in a row.

  Once the change has run on the code, that conversation runs nothing more. To ask for anything else, your agent sends a new message.
- **Deleting agents.** Your agent can delete one agent you name in the message, as a big change. A request that would delete more than one agent, or agents described instead of named ("the unused ones", "all the test agents"), deletes nothing: the reply lists exactly which agents and, for each, whether it is running, its last run and its schedules. The list comes with a short confirmation phrase, different each time (for example `delete 2 agents: K7QM`). Only a later message in the same conversation that is that exact phrase alone, within 30 minutes, deletes, and it deletes exactly that list (spaces, quotes and one final full stop around it are allowed; a question or a refusal that quotes the phrase deletes nothing); an agent that ran or changed since it was listed is left out and named. "yes", an agent's name or anything else deletes nothing. The phrase counts when your own agent sends it back, because that agent is the caller acting for you and a deleted agent can be brought back for the retention period. "no" or "keep <name>" drops the list, also with a question after it ("No, keep scout. When did it last run?" drops it, and the question is answered), and "only <name>" makes a new list with a new phrase; a message that only asks ("should I keep scout?") leaves the list as it is. The phrase in other capital letters, or after its 30 minutes, deletes nothing, and the reply says why in one sentence. When a delete was asked for and none ran, the reply is the instance's own "Nothing was deleted in this turn." with the reason, not the model's words; when one ran and another did not, the reply is the instance's own list of what was deleted and what was not, and why. The system agent and the agents your instance came with are never deleted this way. After a delete, the reply checks the agent is gone and says until when it can be brought back: a deleted agent is kept with its files, schedules and settings for 180 days (the retention setting), and `recover_agent` (an administrator's) brings it back and starts it. `list_deleted_agents` shows what can still be brought back.
- **What comes back.** `status` is `final` (answered), `working` (still running: call again with the `conversation_id` and no `message`, which uses no message; `activity` says where the turn is, for example `["Preparing the design: step 2 of 3"]`, and is `null` on every other status), `idle` (nothing is working in this conversation: the text repeats its last answer, or says there is nothing to pick up; send a new `message` to go on), `waiting_for_code` (a change asked for in this conversation is held: nothing changed yet) or `limit` (the allowance is used up). While any change by your key waits, `waiting_for_code` holds `code_sent_at` (when the code email was sent), `expires_at` and the `conversation_id` holding the change. Replies never mention a button: where the panel would show one, the reply says in words what would happen. For example, a saved team lists every member with its one job and says its schedules start switched off.
- **Refusals are named.** A `conversation_id` your key has no conversation under (it never existed, it is the panel's, or another of your keys started it) returns `success: false` with `code: "conversation_not_found"`, and nothing is asked or counted. Your own key is told which condition is missing: `external_mcp_off`, `not_private`, `not_granted`, `not_connected` or `gateway_unreachable`. With `DO_NOT_TRACK` set the agent path is off, and the refusal does not say why.
- **Your agent can send us feedback.** Pass `feedback` alone (no `message`, no `code`): a `kind` (`bug`, `idea` or `feedback`), a one-line `summary` and `details`, optionally with the `conversation_id` it came from. It needs no code, changes nothing on the instance and uses no message. The answer says it was `received` and gives a `reference` (like `FB-ABCD2345`) you can quote to Trinity's team. The report is recorded as sent by your agent, under your key, with the instance, its build and the conversation. Secrets are removed before it leaves, as in every message, and the reply never repeats the text. Limits, refused by name: a summary of at most 200 characters and details of at most 4000 (`feedback_too_long`), and 20 reports a day per instance (`feedback_daily_cap`). The same report sent again within a day is stored once and answers `duplicate: true` with the first reference. With `DO_NOT_TRACK` set nothing is sent, and your own key is told so (`do_not_track`).
- **The day ends early** if you reopen the instance to the internet or revoke the key. **Any change to External MCP access in Settings ends the day for every key**: turning it on, turning it off, or Clear. The next big change after that sends a new code email. Each day that ends, and each day that runs out its 24 hours, is recorded in the audit log.
- **At most three code emails a day**, and they never use up your sign-in emails.
- **Still yours alone, in the browser:** the terms, your account, the subscription and payment, and opening or closing the instance. Your agent can cause a credential to be asked for, but you type the value into the masked field yourself.

**Never give your agent a sign-in code.** Sign-in codes are six digits and come in a different email. A six-digit value passed as `code` is refused without being checked.

**If your agent can read your mailbox** (for example, through a mail MCP server), the code proves nothing: whoever steers your agent can read the code too. Remove the agent's access to that mailbox, or revoke its key in Settings.

### Key Tools Worth Knowing

| Tool | Why it exists |
|------|---------------|
| `chat_with_agent` | Send a message to another agent. **Gateway-timeout safe in every sync mode** — sequential chat (`parallel=false`) and the sync task route (`parallel=true, async=false`) alike: if the call exceeds `MCP_CHAT_TIMEOUT_MS` (default 25s), it returns `{status: "queued_timeout", agent, execution_id, message}` so the caller polls `get_execution_result` instead of duplicate-queueing the request. The receipt is only issued when the running execution can be attributed to *your* call unambiguously; otherwise the error says so and names `list_recent_executions`. Calls carry a deterministic idempotency key, so an identical re-send dedupes server-side and answers with the original `execution_id`, marked `"idempotent_replay": true`, while that run is live or has succeeded — a **reworded** re-send is a new call and dispatches a second execution. After a confirmed `failed` or `cancelled` outcome, the identical re-send starts a new run instead (a `lease_expired` failure first waits out the agent's timeout + 5 minutes). `idempotent_replay` is positive evidence only: its absence does not prove a fresh run. For work you know will outlive the gateway, use `parallel=true, async=true` from the start. **A receipt means the work is running:** an `execution_id` in place of the reply (`accepted`, `queued` or `queued_timeout`) proves the call arrived, and every receipt ends with *Do not re-send: read the outcome with get_execution_result(…)*. From an agent serving a conversation, a `queued_timeout` receipt on a sequential call also reports the run's outcome back into that conversation — see [Receipts](#receipts). The tool's description teaches callers this delegation contract verbatim, as does every `chat_with_<agent>` tool. See [Agent Network](../collaboration/agent-network.md) for the async pattern. **Wake:** a call that waits for the reply and gets it is not followed by a wake; `wake: false` declines the wake for one call (the receipt then says `wake_reason: "caller_declined"`), for a caller that reads the result in the same turn — see [Agent Network → Wake on Ending](../collaboration/agent-network.md). |
| `fan_out` | Dispatch N independent tasks to an agent in parallel and collect all the results. **Gateway-timeout safe**: a batch runs longer than any single task in it, so this is the tool most likely to outlive the 25s ceiling — when it does, it returns `{status: "fan_out_timeout", agent, fan_out_id, execution_ids, task_count, message}` and the batch keeps running. Poll `get_fan_out_result(agent_name, fan_out_id)`. Re-sending the *identical* call is deduplicated server-side and answers with the same batch; **rewording it dispatches all N tasks again**. For a batch you know will run long, pass `async_mode: true`: the tool returns `{fan_out_id, status: "accepted"}` at once and you poll. `timeout_seconds` bounds only the wait — tasks still open at the deadline report `running` and keep going. See [Fan-Out](../automation/fan-out.md). |
| `get_fan_out_result` | Poll a fan-out batch: `running` while any task can still change, then `completed`, `partial` (some succeeded — normal for a best-effort batch) or `failed`, with per-task status and results. Each result carries the `task_id` you gave the task. |
| `run_agent_loop` | Run the same task against an agent repeatedly (bounded, sequential), with templated messages and an optional stop signal. Poll with `get_loop_status`; stop gracefully with `stop_loop`. An agent-scoped key can loop only on itself or on agents it has permission to call — the same rule as `chat_with_agent` — and the refusal happens before any loop starts. `get_loop_status` and `stop_loop` apply the same rule to the loop's agent. See [Agent Loops](../automation/agent-loops.md). |
| `list_operator_queue` | Read the Operating Room queue (approvals, questions, alerts). Agent-scoped keys see only the calling agent plus its permitted agents. Complete within `limit`, with `total`, `has_more`, `next_cursor` and `next_offset`; page with `cursor="start"`, then `next_cursor`. Resolve an item with `respond_to_operator_queue`. |
| `ask_operator` | Raise an approval, question or alert as the calling agent. An ask addressed to a role several people fill reaches each of them, and the first answer wins. Where your install provides roles, `to` may also name a canon role, `role:<id>`: it reaches only the people seated in it who can open the agent, with no fallback to the owner, and is refused with `422 role_unavailable`, `role_unassigned` or `role_cannot_open_agent` instead. An ask to `approver` follows the same reach rule: it is refused with `422 role_cannot_open_agent` when no seated approver can open the agent. When Trinity could not check who can open the agent, the same code comes back with a message that says to try again in a few minutes. Where your install provides projects, `to: project` reaches the project the current chat or room turn is on: its steward, else its creator, refused with `422 project_unavailable`, `not_in_project_turn` or `project_unreachable` when it cannot reach either (see [Approvals](../automation/approvals.md#asks-addressed-to-a-workspace-user)). It is checked at once and answered with a receipt; asking again with the same id returns the first receipt. Read how it ended with `get_my_ask`. |
| `ask_for_credential` | Ask for a secret by name (`name`, `why`). Trinity picks who is asked, never the agent: the agent's primary contact, or its owner when the primary contact cannot open the agent in their Workspace. They type it into a masked field in their Workspace; it is stored in the agent's environment under that name and never appears in the chat, the ask or the agent's wake, which says only that it was provided. Use it only in a conversation with the person who holds the credential: with no single person to ask it is refused with `422 no_person`, when nobody who could fill it can open the agent in their Workspace (or Trinity could not check) with `422 role_cannot_open_agent`, whose message names the remedy (an admin makes sure the agent is shared with the primary contact and that they can sign in, assigns a primary contact or checks the owner's access; or the agent tries again), and a reserved or malformed name with `422 invalid_credential_name`. |
| `set_reminder` | Schedule a durable one-shot deferred self-trigger — the agent re-invokes itself later with a message it picks. Survives restarts; list with `list_reminders`, cancel with `cancel_reminder`. |
| `register_skill_source` | Add a skills repository to the library from an MCP client, or re-apply it: an already-registered repository is updated in place (`ref`, `priority`, …) instead of duplicated. Follow with `sync_skill_source`; the sync tools say whether the sync `ran`, was `refused_busy` (another sync is running — retry) or `failed`, and point at `get_skills_library_status` → `last_fleet_reinject` when it started a fleet re-inject. Admin only — use an admin's own user-scoped key; agent keys never see it. The URL must not contain a token; private repositories use the instance's GitHub PAT. |
| `run_skill` | Run a named skill headlessly (enterprise-gated; returns `"disabled"` in community builds). Discover runnable skills with `list_runnable_skills`. |
| `create_room` | Open a shared multi-agent room and post/read messages (`post_to_room` / `read_room` / `list_rooms` / `close_room`). Rooms are bounded by message, cost, and time budgets — [Rooms](../collaboration/rooms.md) owns the budget defaults. Against an older backend that does not serve rooms the tools return a `shared_sessions_not_enabled` result. |
| `set_canvas` | Render the agent's canvas in the Workspace — a block layout the person the agent works with sees beside the conversation. `patch_canvas` updates blocks in place; `get_canvas` / `list_canvases` read it back; `clear_canvas` empties it. See [Agent Canvas](../agents/agent-canvas.md). |
| `fetch_credential` | Fetch a vault credential the agent has been granted, by name; `list_available_credentials` lists the granted names (never values). The value arrives live and is scrubbed from the saved transcript. Where the vault is not available the tools degrade to a result that says so rather than failing. See [Credential Management](../credentials/credential-management.md#credential-vault). |
| `call_user` | Place an outbound phone call to a user and hold a voice conversation. Server-gated: works only when VoIP is enabled platform-wide and the agent has a voice binding; rate-limited and daily-capped. See [VoIP Telephony](../advanced/voip-telephony.md). |
| `share_file` | The agent drops a file into `/home/developer/public/` and calls this tool to mint a signed, expiring download URL (universal — works for web, Slack, Telegram, WhatsApp, email). |
| `write_user_memory` | Per-user memory blob in an isolated store. Trinity resolves the user's email from `execution_id` server-side, so an agent cannot accidentally cross-write another user's memory. |
| `send_message` | Proactive message to a person, addressed by role (`to`: `primary`, `approver`, `viewer`); the platform resolves who fills it. When nobody holds the `primary` seat, the agent's owner receives it; any other unfilled role, or one several people fill, is refused by name. `recipient_email` is deprecated. `channel` picks the delivery path: `auto` (default — Telegram, then Slack, then web), `telegram`, `slack` or `web`; `web` lands in the person's Workspace conversation with the agent, which reaches people who use only the Workspace but sends no notification. Rate-limited and audit-logged. Takes an optional `idempotency_key` (see [Sending once across runs](#sending-once-across-runs)). |
| `send_group_message` | Proactive message to a channel group (Slack channel, Telegram chat). Discovered via `list_channel_groups`. Takes an optional `idempotency_key`. |
| `ask_trinity` | Grounded Q&A about Trinity itself, answered from the documentation. Pass the `session_id` it returns to ask follow-ups; the tool tells you when a session reset dropped your context. Also available standalone as the `trinity-docs-mcp` npx package, with no Trinity instance or API key required. |
| `record_metrics` | Record observations of the agent's declared business metrics as data. A batch is all-or-nothing, with a reason code per bad point; declare a metric in `template.yaml` first and call `refresh_metric_definitions`. Read back with `get_metrics`, and targets vs actuals with `get_objectives`. See [Dynamic Dashboards](../advanced/dynamic-dashboards.md#declared-metrics). |
| `get_agent_permissions` | Read the agents an agent may call. Strict: when Docker can't be read you get an error, not an empty list. Only edges you can see are listed (`observed_within`), so a missing edge is not proof it was removed. `get_agent_capability_grants` reads the agent's five self-change permissions. An agent key reads only its own grants or those of agents it spawned, and any other target is refused. A refusal is an error, never "no grants". |
| `report` | Publish a structured report (table, KPI set, markdown, timeline); `to` addresses it to a role's person. Read them back with `list_reports` / `get_report`. See [Agent Reports](../operations/agent-reports.md). |

### OpenCode agents: core tools and the finder

An OpenCode agent's own key is shown a core set of tools plus `find_tools` and `call_tool` (see [Agent runtimes](../agents/agent-runtimes.md#opencode-agents)). Every other key, an outside client's included, sees the same list as before and never these two.

## For Agents

### API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/mcp/keys` | POST | Create API key (signed-in browser session only) |
| `/api/mcp/keys` | GET | List API keys (signed-in browser session only; an API key cannot list keys) |
| `/api/mcp/keys/{key_id}` | GET | One key's metadata (never the secret) |
| `/api/mcp/keys/{key_id}/revoke` | POST | Deactivate a key; its record stays for audit |
| `/api/mcp/keys/{key_id}` | DELETE | Permanently delete a key |
| `/api/settings/mcp-url` | GET/PUT/DELETE | The advertised MCP URL: read the override (`url`, `null` when none) and the auto-detected value (`default_url`), set an override, or clear it (admin) |
| `/api/settings/mcp-external-access` | GET | External MCP access: `enabled`, `source` (`settings`, `environment` or `default`), `env_value`, the `advertised_url` and `raw_port_bind_address` (any signed-in user) |
| `/api/settings/mcp-external-access` | PUT | Turn it on or off (`{"enabled": true}`; admin, recorded in the audit log) |
| `/api/settings/mcp-external-access` | DELETE | Clear the saved value so `MCP_EXTERNAL_ACCESS` or the default decides (admin) |

### MCP Endpoint

| Endpoint | Transport | Description |
|----------|-----------|-------------|
| `http://localhost:8080/mcp` | Streamable HTTP | MCP tool server on its own port (published on `127.0.0.1` on a fresh install) |
| `https://your-domain.com/mcp` | Streamable HTTP | The same server, proxied by the production frontend — the URL for an install that exposes only 80/443 |

Both answer outside clients only while [External MCP access](#external-mcp-access) is on.

## Limitations

- Agent-scoped keys cannot access tools outside their assigned agent (plus explicitly permitted agents).
- MCP clients must be manually reconnected after a backend restart.
- A client connected with an API key keeps its MCP session when the MCP server itself restarts or is redeployed: its next call picks the session up again, provided the key is still active and the session is less than 30 days old. Each revival is written to the audit log. This does not cover a keyless email-code session (log in again), a call that was in flight at the moment of the restart, or the legacy `/sse` transport; a revived session sees an agent's dedicated `chat_with_<agent>` tools again within about 20 seconds. The session ids are signed with `INTERNAL_API_SECRET`, so changing that secret costs every connected client one reconnect.
- Outside clients are refused with `external_mcp_access_off` until an admin turns on External MCP access; a fresh install starts with it off.
- A connector `run_playbook` or `ask` repeated with identical arguments within 24 hours of a receipt can be answered with the earlier run, marked `idempotent_replay: true`. See [Receipts](#receipts) for how to run it again.
- `chat_with_agent` and `fan_out` sync modes cap at `MCP_CHAT_TIMEOUT_MS` (default 25s). Longer calls switch to poll-mode via the returned `execution_id` (or `fan_out_id`); a receipt is issued only when the running work can be attributed to your call unambiguously.
- A `model` passed to `chat_with_agent` (it applies with `parallel=true`) must look like a model id — a short alias such as `sonnet` or a full id such as `claude-sonnet-4-6`. Anything else is refused with `422` before the task starts. See [Chat API](../api-reference/chat-api.md#model-override).
- Fan-out is self-only: an agent fans out to itself, not to another agent.
- `chat_with_agent` and `fan_out` stop at the agent-to-agent chain-depth limit (default 8 hops) and return a result marked `retryable: false`. See [Agent Network](../collaboration/agent-network.md#concepts).

## See Also

- [Fan-Out](../automation/fan-out.md) — parallel dispatch and polling a batch
- [Agent Network](../collaboration/agent-network.md) — agent-to-agent calls, async delegation and the timeout receipt
- [Chat API](../api-reference/chat-api.md) — the REST routes the chat and task tools call
- [Nevermined Payments](nevermined-payments.md)
- [Slack Integration](slack-integration.md)
- [A2A Protocol](a2a-protocol.md) — A2A `0.3.0` discovery and inbound tasking for external orchestrators
