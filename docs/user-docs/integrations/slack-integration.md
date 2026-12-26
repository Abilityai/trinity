# Slack Integration

Connect agents to Slack workspaces. Supports DMs, @mentions in channels, multi-agent routing, and thread continuity.

## Concepts

- **Channel Adapter** -- Pluggable abstraction for external messaging platforms. Slack, Telegram, and WhatsApp are implemented on the same interface.
- **Socket Mode** -- Default transport using a WebSocket connection. No public URL required. Configured via a Slack App Token (`xapp-...`).
- **Webhook Mode** -- HTTP webhook transport for production environments (fallback option).
- **Multi-Agent Routing** -- Multiple agents can share one Slack workspace. Each agent is bound to a dedicated channel. DMs are routed to a default agent; @mentions in channels route to the bound agent.
- **Thread Tracking** -- The bot automatically responds to thread replies without requiring an @mention.

## How It Works

### Platform Setup (Admin -- Settings Page)

1. Create a Slack app at [api.slack.com/apps](https://api.slack.com/apps). Give it the bot token scopes `im:history`, `im:read`, `im:write`, `chat:write`, `chat:write.customize`, `users:read.email`, `app_mentions:read`, `channels:read`, `channels:manage` and `reactions:write`; subscribe it to the `message.im` and `app_mention` events; enable **Socket Mode** and create an app-level token with `connections:write`; and add `https://your-domain.com/api/public/slack/oauth/callback` as an OAuth redirect URL. The same checklist is shown inline in Settings.
2. Go to **Settings → Integrations** and find the **Slack Integration** section.
3. Under **OAuth Credentials**, enter the app's **Client ID**, **Client Secret** and **Signing Secret** and click **Save Credentials**. The client secret, signing secret and app token are stored encrypted at rest (see [Credential Management](../credentials/credential-management.md#platform-level-credentials)).
4. Under **Transport Connection**, paste the app-level token (`xapp-...`) and click **Connect** to start the Socket Mode transport. The badge shows **Socket Mode**, **Webhook** or **Disconnected**.
5. Click **Install to Workspace** (**Reinstall to Workspace** once a workspace is connected) to complete the platform-level OAuth and obtain the bot token. Then bind agents to channels from each agent's **Settings › Channels**.

After Slack's consent screen, Trinity sends you back to `FRONTEND_URL` when it is set, otherwise to the **Public URL** under **Settings → General** — the same address the OAuth redirect URL is built from. Only when neither is set does it fall back to `http://localhost`, which is a dead page on a server install even though the install itself succeeded. The same applies to the per-agent install.

### Per-Agent Channel Binding (Agent **Settings › Channels**)

1. Open the agent detail page and open **Settings › Channels**.
2. Under **Messaging**, click **Configure** on the **Slack** row — the Slack configuration opens in a dialog.
3. Click **Create Channel**. A dedicated Slack channel is created and bound to this agent.
4. All messages in that channel are routed to the bound agent.
5. To disconnect, click **Unbind**.

### Changing the DM-Default Agent

DMs to the Slack bot are routed to the workspace's **DM-default agent**. By default the first agent bound to a workspace becomes the DM default, but you can reassign it at any time.

1. Open the agent detail page for the agent you want to receive DMs.
2. Go to **Settings › Channels** → **Messaging** → the **Slack** row.
3. Click **Set as DM Default**.
4. The previous DM-default agent retains its channel binding but no longer receives DMs.

**Rules:**
- Only one agent per workspace can be the DM default at a time.
- You cannot unbind the current DM-default agent while other agents are still bound to the workspace. Reassign the DM default to another agent first, then unbind.
- Changing the DM default takes effect immediately — no restart required.

### Message Flow

```
Transport -> Adapter -> Router -> Agent -> Response
```

| Message Type | Routing |
|--------------|---------|
| DM to bot | Default agent |
| @mention in channel | Bound agent for that channel |
| Thread reply (no @mention) | Same agent that was originally mentioned |

**Inbound files.** Files attached to a Slack message are downloaded through a host allow-list: the authenticated first request may only go to Slack's own API host, and a redirect is followed only to Slack's file and edge-CDN hosts, over HTTPS, with each hop re-checked and a bounded number of hops. A download to any other host is refused and logged as an error — so a file that fails to reach your agent is visible in the logs rather than silently dropped.

### Agent Identity in Channels

- **The agent sees who's talking and where.** Channel (non-DM) messages reach the agent with an identity prefix such as `[Channel: #engineering]` / `[From: John Smith (@johndoe)]`, so it can address people by name and adapt to the room. DMs stay clean — no prefix.
- **The agent replies as itself.** Replies post with the agent's name and its avatar as the per-message bot icon (via the `chat:write.customize` scope), so multiple agents in one workspace are visually distinct.

By default, every agent shares one workspace bot and is told apart by that per-message name and avatar — so a channel with several agents already reads as distinct voices.

### Signing In

The agent knows you by the email on your Slack profile, and that is enough to be let in. It is not enough to be treated as your Trinity account, because a workspace admin can change that email. To be treated as yourself, sign in from a direct message to the bot:

1. Send `login you@example.com`.
2. Reply with the 6-digit code from the email. It is valid for 10 minutes.

For 30 days your direct messages count as coming from that account: the owner and an admin get everything they get in their own chats, and a person the agent is shared with is a shared person. That also means no commands for a shared person, and a Gemini, Codex or OpenCode agent refuses their message, even where visitors may run commands. Send `logout` to go back.

- `whoami` shows the address you signed in with. After 30 days it says how to renew: send `login` with your address again.
- One sign-in covers every agent in the workspace, including agents with their own bot. What you may do is decided for each agent.
- It works in direct messages only. In a channel you stay a visitor, and the bot refuses an address or a code typed there.
- If your profile shows no email and the agent needs one, signing in also gives you access in direct messages.
- After 5 wrong codes for an address in 15 minutes the bot answers "Too many attempts. Try again in a few minutes.", even to the right code. These count together with the same address's Trinity sign-in.

### Per-Agent Dedicated Bots (enterprise)

On the enterprise tier, an agent can have its **own dedicated Slack bot identity** instead of sharing the workspace bot: its own name and avatar, and — the part a shared bot can't do — a bot users can **DM directly** and **`@mention` by name**, right alongside other agents in the same channel. Configure it per agent from the **Dedicated Slack bot** panel on the agent's **Settings › Channels** (enable/disable, replace tokens, remove). In a community build this panel is hidden and the shared-workspace-bot model above applies.

### Voice Replies (Outbound)

The agent can speak its replies as inline MP3 voice clips uploaded into the thread (Slack renders MP3 with a built-in player). Enable the shared **Voice replies** toggle inside the Slack dialog — see [Voice Replies](../advanced/voice-replies.md).

### Proactive Channel Messages

Agents can post to their bound Slack channels without waiting to be mentioned — for scheduled digests, alerts, or follow-ups:

- MCP tools: `list_channel_groups(channel_type: "slack")` discovers the agent's bound channels; `send_group_message(channel_type: "slack", chat_id, message, thread_ts?)` posts to one, optionally into an existing thread via `thread_ts`.
- REST: `GET /api/agents/{name}/slack/channels` lists bound channels; `POST /api/agents/{name}/slack/channels/{channel_id}/messages` posts (owner-gated).
- Proactive posts carry the agent's identity (name + avatar icon), same as replies.
- **Send once across runs.** A recurring agent can pass `idempotency_key` (and optionally `idempotency_ttl`, 60–86400 seconds, default 86400) so the same post reaches the same channel once, however many runs try. A repeat inside the window answers `sent: false` and posts nothing. See [MCP Server → Sending once across runs](mcp-server.md#sending-once-across-runs).

#### Per-Channel Proactive Consent

Posting **proactively** to a Slack channel requires a per-channel consent toggle — distinct from the per-recipient consent that governs proactive DMs. **Binding an agent to a channel is not itself consent**: a newly bound channel *denies* proactive posts by default. The owner enables it in the Slack channel panel, or via `PUT /api/agents/{name}/slack/channels/{channel_id}/proactive`.

- A denied proactive attempt returns a named "not allowed" error (403), kept distinct from *not bound* (404) and *rate-capped* (429), so the agent can relay **why** the post did not land.
- Replying inline to a user's own message never needs consent — this gate applies only to agent-initiated posts.

#### Completion Report-Back

When an agent starts a long-running or delegated job that inherited Slack channel context, it posts a short note back to the **originating channel/thread** on completion — so the room sees the outcome without re-asking.

- Gated on the same per-channel proactive consent above; a channel that denies proactive posts gets no completion note.
- The completion text is credential-sanitized before it is posted.
- A normal inline Slack reply is never double-reported — the report-back fires only for jobs that finish out of band.

#### Proactive Rate Limits

Proactive channel posts are rate-limited over a rolling **1-hour window**. The caps are **defaults, admin-configurable in Settings** (`0` = unlimited):

| Cap | Default |
|-----|---------|
| Messages per channel per hour | 10 |
| Messages per agent per hour | 100 |

Message body cap: 4,000 characters. Read or update the caps via `GET /api/settings/proactive-rate-limits` and `PUT /api/settings/proactive-rate-limits` (per-key integer, `0..max`).

### Rate Limiting

| Setting | Default |
|---------|---------|
| Messages per window per Slack user | 30 |
| Window duration | 60 seconds |
| Execution timeout | 120 seconds |
| Allowed tools | WebSearch, WebFetch |

Rate limit and tool values are configurable via settings (`channel_rate_limit_max`, `channel_rate_limit_window`, `channel_allowed_tools`); `Read` is added automatically when the message carries readable files. The tool list is a visitor's, and today every Slack sender is treated as a visitor, because Slack cannot yet recognise a person. It is applied only while the platform setting `allowed_tools_enforcement` is `on` (off by default); with it off, a reply's tools are set by the agent's guardrails, such as **Visitor shell**.

## For Agents

### API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/settings/slack` | GET / PUT / DELETE | The Slack app's OAuth credentials (Client ID, Client Secret, Signing Secret), admin-only; a read returns masked values only |
| `/api/settings/slack/status` | GET | Connection state |
| `/api/settings/slack/connect` | POST | Start Socket Mode |
| `/api/settings/slack/disconnect` | POST | Stop transport |
| `/api/settings/slack/install` | POST | OAuth install |
| `/api/agents/{name}/slack/channel` | GET | Channel binding status |
| `/api/agents/{name}/slack/channel` | POST | Create and bind channel |
| `/api/agents/{name}/slack/channel` | DELETE | Unbind channel |
| `/api/agents/{name}/slack/channel/dm-default` | PUT | Set this agent as the DM default for its workspace |
| `/api/agents/{name}/slack/channels` | GET | List channels bound to this agent (for proactive messaging) |
| `/api/agents/{name}/slack/channels/{channel_id}/messages` | POST | Post a proactive message to a bound channel (owner-gated, rate-limited; optional `idempotency_key` / `idempotency_ttl`) |
| `/api/agents/{name}/slack/channels/{channel_id}/proactive` | PUT | Toggle per-channel proactive consent (owner-gated) |
| `/api/settings/proactive-rate-limits` | GET | Read proactive rate-limit caps |
| `/api/settings/proactive-rate-limits` | PUT | Update proactive rate-limit caps (admin; per-key integer `0..max`, `0` = unlimited) |

Full request/response schemas are in the [Swagger docs](http://localhost:8000/docs).

## Limitations

- Only one Slack workspace can be connected per Trinity instance.
- Webhook Mode requires a publicly accessible URL.
- Thread tracking applies only to threads started by a bot message or @mention.
- Rate limits are per Slack user, not per agent.
- In a channel the agent does not use what it remembers about you, does not save anything to it, and does not record your answers as decisions. A file it shares there is not listed in your Workspace Files tab. Everyone in the channel reads the reply, so these belong to direct messages.
- Anyone who takes over your Slack account writes as you until you send `logout` or the 30 days end.
- Signing in does not open an agent in a channel: there, an agent that needs a verified email uses only the one on your Slack profile.
- When a Slack user signs in, or an agent asks them to reply with their email for verification, code requests are capped at 5 per user, 3 per address and 20 per workspace in 10 minutes; over a cap the bot replies *Too many sign-in code requests. Try again in 10 minutes.* and the user can retry after the window.

## See Also

**Trinity docs:**

- [Agent Sharing & Access](../sharing-and-access/agent-sharing.md) — the **Settings › Channels** that hosts the Slack dialog
- [Voice Replies](../advanced/voice-replies.md) — spoken replies across channels
- [Telegram Integration](telegram-integration.md) · [WhatsApp Integration](whatsapp-integration.md)

**External references:**

- [Slack: Socket Mode](https://api.slack.com/apis/socket-mode) — the default transport (no public URL needed)
- [Slack: chat.postMessage](https://api.slack.com/methods/chat.postMessage) — the message-posting primitive, including `username`/`icon_url` customization
