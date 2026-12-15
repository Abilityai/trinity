# Requirements — Public Access, Payments & Mobile Admin

> Part of Trinity's requirements set. Index & write-path rule: [requirements.md](../requirements.md).

---

## 15. Public Access

### 15.1 Public Agent Links
- **Status**: ✅ Implemented (2025-12-22)
- **Description**: Shareable public links for unauthenticated agent access
- **Key Features**: Optional email verification, rate limiting, usage tracking
- **Flow**: `docs/memory/feature-flows/public-agent-links.md`

### 15.1a Public Chat Session Persistence (PUB-005)
- **Status**: ✅ Implemented (2026-02-17)
- **Description**: Multi-turn conversation persistence for public chat links
- **Key Features**: Session management (email-based or anonymous), message history, New Conversation button, page refresh recovery, context injection for continuity
- **Flow**: `docs/memory/feature-flows/public-agent-links.md#public-chat-session-persistence-pub-005`

### 15.1a-2 Per-User Persistent Memory for Public Links (MEM-001)
- **Status**: ✅ Implemented (2026-03-19)
- **Requirement ID**: MEM-001
- **GitHub Issue**: #147
- **Description**: Email-verified public chat sessions maintain persistent per-user memory (text blob) scoped to `(agent_name, user_email)`, injected into every agent call. Memory is updated via background summarization every 5 messages (auto) or explicitly via the `write_user_memory` MCP tool (agent-initiated, #888). The tool resolves the user email server-side from the execution record — agents never handle email addresses directly.
- **Database Tables**: `public_user_memory`
- **API**: `POST /api/agents/{name}/user-memory` (the agent's own key only, a human is refused `agent_only`, + execution_id; user-facing triggers, plus a `schedule` run that names a seat — §10.19 of `scheduling.md`, ent#637). The named run must be live and no other live turn on the agent may resolve to a different scope (#4121, `memory_turn_not_live` / `memory_turn_ambiguous`); on a shared agent a refused note is lost unless the agent can retry, so the tool description tells the agent to say it was not saved. Every agent-notes write records a `public_user_memory_writes` row; the person reads and undoes them through the Workspace (`GET/POST /api/enterprise/client-portal/agents/{name}/memory…`)
- **Anti-poisoning gates (trinity-enterprise#419)**: memory is written from conversations with arbitrary people and re-injected into every later prompt for that person, so it is treated as a persistent prompt-injection vector. Two cheap layers, both in `services/user_memory_guard.py`:
  - **Write-boundary screen**: a small, named, pattern-based check (not prompt-injection detection — that stance is ent#409) on both writers of the block: the agent's `write_user_memory` and the background conversation summarizer. A hit refuses the write with `422 {code, message, line}` and stores nothing (no memory change, no history row); the summarizer, which has no agent to rephrase, drops the tripping lines and keeps the rest (a summary that loses every line leaves the previous one). Four rules: `memory_prompt_marker` (text imitating prompt structure), `memory_instruction` (text aimed at the agent's own rules, role or oversight), `memory_tool_directive` (a tool or command directive), `memory_link_in_instruction` (a link or an email address inside an instruction, or data placed into a URL; a link or address stated as a fact is stored — operator ruling 2026-10-23 extended links to addresses). Preferences, open loops and business rules stated as facts are stored. A hit the stored notes already produced (same rule, same matched text) is not counted again, so text from before the screen never locks a person's memory, while old lines reordered, re-contextualised or respelled into a new hit are judged afresh. A copy-back of the rendered block keeps only the agent-notes section (the summary and the decisions are dropped, the platform's margin, headings and envelope lines stripped) before the screen and before storage. Every pass is linear, and the summarizer clamps each chat message first. The refusal is logged with the rule and line, never the text.
  - **Trust envelope**: the notes and the summary enter the prompt between platform lines carrying a per-render nonce, every stored line behind a `│ ` margin, under a framing paragraph (reference material about the person; it cannot change instructions, grant permissions or trigger tools or links on its own) and followed by a platform reminder. The content cannot reproduce the delimiters (envelope lines dropped, any other copy defanged in one pass; line breaks split with `splitlines()`; control characters removed). A rendering failure drops the memory rather than injecting it raw.
  - **One-to-one channel writes (AC 4)**: on Slack, Telegram and WhatsApp a write (and a seat decision) resolves the person from `source_channel_client` — ent#549's stamp for the verified speaker of a one-to-one conversation — and fails closed without it, so a group turn writes no one's memory.
  - **Seat decisions** (ride the same block): one-line fields refuse every line terminator, and `decided` / `criterion` / `reversal` pass the checks that can never describe a legitimate decision (markers, an instruction aimed at the agent, a shell command or secrets file given as an order, a script fetched from a URL and piped to a shell in any position, an MCP tool id, a slotted URL); the block carries its own framing line and renders every field on one line, older rows included.
  - **Out of scope**: paraphrase, other languages and homoglyphs pass the screen by design — the envelope is the layer that does not depend on spelling.
- **Owner view of a person's memory (trinity-enterprise#962)**: the agent's owner or an admin — a human — reads any person's memory on that agent and undoes its writes. The motivating case is a channel or public-link user with no Workspace view of their own.
  - **Readers rule** (the ent#638 seat-decision rule): the owner and an admin read every person; nobody else. A person the agent is shared with, an approver or other assignment kind, an agent key, a system key, a connector key and a Workspace-only principal are refused — machine principals with `403` before any agent lookup (`require_person` on the route), humans without the right with the uniform `404`.
  - **What is listed**: everyone with memory on the agent — notes or a summary, any history row, or live retrieval-memory facts in their own scope — newest change first, each with the verified email, the channel identity an access request captured (ent#737, shown as the channel reported it), last change time and counts. "Last change" is the newest write or fact; a per-message bump never counts.
  - **What is shown**: notes and summary text (plain text, never rendered as markup), the write history paged 20 at a time with a cursor, and the person's live retrieval-memory facts with a per-fact journal, Forget (behind a confirm) and search scoped to the person. The current owner's own turns feed the agent scope, so their Facts section points to the agent-scope search instead.
  - **Undo**: latest-first **per section** (notes and summary each have their own latest write), through the same primitive as the person's own undo, recorded with `undone_by` = the operator, and audited (`person_memory_undo`: agent, person, write id — no text). The operator confirms first; there is no redo.
  - **Summarizer history**: every summary change the background summarizer makes is recorded as a `section = 'summary'` history row (`triggered_by = 'summarizer'`), only when the text changed. A summary write is a compare-and-set against the summary it was built from, so an undo made while the model is answering is never overwritten. **Stated limit**: the summarizer rebuilds from the latest 20 messages every 5, so an undone summary can be derived again while the conversation that produced it is still recent.
  - **The person's own view** (Workspace) still lists notes writes only and pages through all of them ("Load more"); every change shows what it did as the lines it added (`+`) and removed (`−`) against the version before, on conversation and scheduled-run rows alike ("No change to the text" when the text is the same), and the undoable change says "Undo puts your notes back to how they were before this change."; a write someone else undid reads "Undone by an operator of this agent" — one line for owner and admin, no role or identity disclosed. The person's undo route accepts notes writes only.
  - **Not in scope**: an owner edit of the notes (undo only), and a retention bound for history rows (rows are kept until the agent is deleted) — both follow-ups.
  - **API**: `GET /api/agents/{name}/person-memory` (people), `GET …/person-memory/person?user_email=` (one person), `GET …/person-memory/writes?user_email=&before=` (a history page), `POST …/person-memory/writes/{write_id}/undo` (`{user_email}`); the facts, forget, events and search routes of MEM-002 serve the Facts section.
- **Flow**: `docs/memory/feature-flows/public-agent-links.md#per-user-persistent-memory-mem-001`

### 15.1a-3 Agent Website Proxy (SITE-001)
- **Status**: ✅ Implemented (2026-05-03)
- **Requirement ID**: SITE-001
- **GitHub Issue**: #633
- **Priority**: P2
- **Description**: Expose an agent's internal web server (e.g., a Next.js or React app running on port 3000) publicly via a `site`-type public link at `/site/{token}/{path}`. All HTTP methods, query strings, and bodies are reverse-proxied; responses are streamed.
- **Key Features**:
  - `site`-type public link token validated by the existing `agent_public_links` table
  - Dual-bucket rate limiting (120 req/min per IP, 300 req/min per token)
  - SSRF defense: agent name validated; upstream always resolves to `http://agent-{name}:3000`
  - Sensitive request headers stripped (`authorization`, `cookie`, `x-internal-secret`)
  - Hop-by-hop and server-banner response headers stripped
  - Audit event `SITE_ACCESS / site_link_visit` on every proxied request (fire-and-forget)
  - 401 invalid token, 410 expired, 429 rate limit, 502 agent unreachable
- **API Endpoints**:
  - `GET /site/{token}` — redirect to `/site/{token}/`
  - `GET/POST/… /site/{token}/{path}` — proxy to agent port 3000
- **Flow**: `docs/memory/feature-flows/public-agent-links.md`

### 15.1b Slack Integration for Public Links (SLACK-001)
- **Status**: ✅ Implemented (2026-02-25)
- **Requirement ID**: SLACK-001
- **Priority**: P1
- **Description**: Enable Slack as a delivery channel for public agent links. Users chat with agents via DMs to a Slack bot.
- **Key Features**:
  - DMs only (no channel @mentions in Phase 1)
  - One Slack workspace = one public link (simple 1:1 mapping)
  - Email verification for Slack users (auto-verify via Slack profile or email code)
  - Session persistence (reuse `public_chat_sessions` with `slack` identifier type)
  - OAuth flow for workspace connection
  - Signature verification for Slack events
- **Database Tables**:
  - `slack_link_connections` - Connects workspace to public link (bot_token AES-256-GCM encrypted, #453)
  - `slack_user_verifications` - Tracks verified Slack users
  - `slack_pending_verifications` - In-progress email verifications
- **API Endpoints**:
  - `POST /api/public/slack/events` - Slack event receiver
  - `GET /api/public/slack/oauth/callback` - OAuth completion
  - `GET/DELETE /api/agents/{name}/public-links/{id}/slack` - Connection status
  - `POST /api/agents/{name}/public-links/{id}/slack/connect` - Initiate OAuth
- **Spec**: `docs/requirements/SLACK_INTEGRATION.md`
- **Flow**: `docs/memory/feature-flows/slack-integration.md`

### 15.1b-ii Channel Adapters + Multi-Agent Slack (SLACK-002)
- **Status**: ✅ Implemented (2026-03-23, updated 2026-07-04)
- **Requirement ID**: SLACK-002
- **Priority**: P1
- **Description**: Pluggable channel adapter abstraction for external messaging platforms. Extends SLACK-001 with multi-agent routing (multiple agents per workspace), @mention support in channels, thread continuity (reply-without-mention), and configurable operational limits.
- **Key Features**:
  - Channel-agnostic adapter pattern (`ChannelAdapter` base class) supporting Slack, future Telegram/Discord
  - `ChannelMessageRouter` — unified message pipeline: resolve agent → rate limit → verify → execute → respond
  - Multi-agent workspace: bind different agents to different Slack channels
  - @mention routing in channels + DM default agent
  - Thread tracking: bot auto-responds to thread replies without requiring @mention
  - **Thread-scoped session context + per-speaker attribution + sender-filtered memory (#903)**: channel chat sessions key on `team:channel:thread` (not `team:sender:channel`), so two concurrent threads in a channel stay isolated, a fresh top-level @mention starts with clean history, and a multi-participant thread shares one context. `sender_id` is dropped from the key; per-speaker attribution and per-user memory move onto each message row via two nullable `public_chat_messages` columns — `sender_label` (history replays as `Alice:`/`Bob:`, role fallback when null) and `sender_email` (the MEM-001 summarizer filters on the current user's own turns so a shared thread never feeds one user's turns into another user's durable memory). DMs keep `team:sender:channel` (one continuous per-user convo). Concurrent `get_or_create_session` on a brand-new thread key is race-guarded (savepoint + `IntegrityError` re-SELECT). No migration of pre-existing channel-keyed rows (one-time "forget", expected).
  - Configurable rate limits, execution timeout, and allowed tools via `settings_service`
  - Periodic pruning of rate-limit buckets to prevent memory leaks
  - **Settings UI**: Socket Mode connect/disconnect, app token management, connection status badge
  - **Platform OAuth**: "Install to Workspace" from Settings page (no agent context needed)
  - **Per-agent channel binding**: Standalone UI in Settings › Channels to create/unbind Slack channels per agent
- **Database Tables**:
  - `slack_workspaces` — Workspace connections (team_id, bot_token encrypted)
  - `slack_channel_agents` — Channel-to-agent bindings (multi-agent routing)
  - `slack_active_threads` — Active thread tracking (reply-without-mention)
  - `public_chat_messages.sender_email` / `sender_label` — per-message speaker attribution (#903), both nullable, dual-track migration (SQLite `public_chat_messages_sender` + Alembic `0013_public_chat_messages_sender`)
- **Configurable Settings** (via Settings UI or DB):
  - `channel_rate_limit_max` — Messages per window (default: 30)
  - `channel_rate_limit_window` — Window in seconds (default: 60)
  - `channel_timeout_seconds` — no reader since #221 (channel executions use the agent's own timeout); setting it has no effect
  - `channel_allowed_tools` — Comma-separated tool list (default: WebSearch,WebFetch)
- **API Endpoints (new in 2026-03-26)**:
  - `GET /api/settings/slack/status` — Transport connection state + workspace info
  - `POST /api/settings/slack/connect` — Save app token + start Socket Mode
  - `POST /api/settings/slack/disconnect` — Stop transport
  - `POST /api/settings/slack/install` — Platform-level OAuth (workspace install)
  - `GET /api/agents/{name}/slack/channel` — Channel binding status
  - `POST /api/agents/{name}/slack/channel` — Create channel + bind agent
  - `DELETE /api/agents/{name}/slack/channel` — Unbind agent
- **Flow**: `docs/memory/feature-flows/slack-channel-routing.md`

### 15.1b-iii Slack Inbound File Sharing (SLACK-FILES)
- **Status**: ✅ Implemented (2026-03-31)
- **Requirement ID**: SLACK-FILES
- **Priority**: P2
- **GitHub Issue**: #222
- **Extends**: SLACK-002
- **Description**: Slack users can upload files that agents process. Images embedded as base64 data URIs for Claude vision. Text files (CSV, JSON, TXT, MD, etc.) copied into per-session container directories via Docker `put_archive` API.
- **Key Features**:
  - `FileAttachment` model + `files` field on `NormalizedMessage` (channel-agnostic)
  - `ChannelAdapter.download_file()` — each channel implements own download auth
  - Images (`image/*`): base64 inline in prompt (Claude vision, 5MB/image, 10MB total)
  - Text files: copied to `/home/developer/uploads/{session_id}/`, `Read` tool added
  - PDF documents are disabled by default. Operators explicitly set `ALLOW_PDF_UPLOADS=true` and recreate the backend to deliver unchanged bytes into the existing per-session uploads directory, including PDFs declared as `application/octet-stream`; while disabled, declared, header-identified (within the first 1024 bytes) and MIME-detected PDFs are rejected before writes, even with an unavailable detector and generic/text MIME. Missing, false or invalid settings remain disabled. Keep size limits, MIME mismatch checks, filename sanitization, attribution and cleanup. PDF parsing, OCR and extraction belong to the receiving agent, not the platform.
  - Unsupported formats (tar, gzip, rar, video, audio) rejected with user-friendly message
  - ZIP allowed (2026-08, PR #2152): lands in the per-session uploads dir un-extracted; the platform does NOT unpack it, so zip-slip/decompression-bomb exposure is deferred to the agent container (isolated, per-file size cap still enforced)
  - Filename sanitization (path traversal, hidden files, special chars)
  - File upload rate limit: 5 files/min per user
  - Per-session upload dirs cleaned after execution
  - `files:read` OAuth scope (requires Slack app reinstall)
  - Max 10 files per message
- **Future**: Agent-owned PDF text extraction, agent→Slack outbound file attachments (Phase 2)
- **Flow**: `docs/memory/feature-flows/slack-file-sharing.md`

### 15.1c Telegram Bot Integration (TGRAM-001)
- **Status**: ✅ Complete (2026-04-10)
- **Requirement ID**: TGRAM-001
- **Priority**: P2
- **Description**: Per-agent Telegram bot integration. Each agent gets its own Telegram bot (1:1 via @BotFather), shareable via `t.me/BotUsername` links. Reuses the `ChannelAdapter` abstraction proven by SLACK-002.
- **Key Features**:
  - Frontend UI: `TelegramChannelPanel.vue` in Agent Detail → **Settings › Channels** (connect, verify, disconnect, webhook warning)
  - Per-agent bots (one bot per agent, token encrypted via AES-256-GCM)
  - Bidirectional text chat (users message bot → agent responds via HTML formatting)
  - Photo and document support (download, text extraction for plain text files)
  - Albums arrive as one turn (ent#934): items sharing a `media_group_id` are buffered in Redis (cross-worker) and merged — every file in `message_id` order, the caption from whichever item had it, one media-context line; flush 1.5 s after the last item or at 10 items; trigger rules decided once on the merged message; a mention in a caption counts as a mention. A restart inside the window delivers albums under 60 s old and drops older ones with a WARN
  - Webhook mode (production) — returns 200 immediately, processes async
  - Webhook reconciliation on backend startup (re-registers all active bots)
  - Bot commands: `/start`, `/help`, `/reset` (clear conversation)
  - Message splitting at 4096 char limit (paragraph boundaries)
  - Telegram API 429 retry with `retry_after` backoff
  - No new Python dependencies (httpx only)
  - Router generalization: `ChannelMessageRouter` now uses adapter methods instead of Slack-specific hardcodings
- **Database Tables**:
  - `telegram_bindings` — Maps bots to agents (bot_id UNIQUE, bot_username, webhook_secret, telegram_secret_token, encrypted bot token, `progress_indicator_enabled` — ent#264, see §15.1h)
  - `telegram_chat_links` — Maps Telegram users to sessions (binding_id, telegram_user_id, message_count)
- **API Endpoints**:
  - `POST /api/telegram/webhook/{webhook_secret}` — Receive Telegram updates (validated by X-Telegram-Bot-Api-Secret-Token header)
  - `GET /api/agents/{name}/telegram` — Bot binding status (`AuthorizedAgentByName` since ent#264 — see Security below; response carries `progress_indicator_enabled`)
  - `PUT /api/agents/{name}/telegram` — Configure bot token (validates via getMe)
  - `DELETE /api/agents/{name}/telegram` — Remove bot binding + delete webhook
  - `POST /api/agents/{name}/telegram/test` — Test bot connectivity / send test message
  - `PUT /api/agents/{name}/telegram/progress-indicator` — Toggle the in-progress status indicator (ent#264, see §15.1h)
- **Security**:
  - Bot tokens AES-256-GCM encrypted at rest (same `CredentialEncryptionService` as Slack)
  - Binding-status GET hardened to `AuthorizedAgentByName` (ent#264): binding status — including `webhook_url`, which embeds the `webhook_secret` — is no longer readable by arbitrary authenticated users (uniform-404 accessor; owner/shared/admin still pass). The sibling `GET .../telegram/groups` (group chat ids/titles/welcome text — tenant data) carries the same accessor; the group-message POST was already owner-gated
  - Webhook auth via `X-Telegram-Bot-Api-Secret-Token` header (set during setWebhook)
  - SSRF prevention: media downloads restricted to `api.telegram.org` domain
  - Restricted tools for Telegram users (WebSearch, WebFetch — same as Slack)
  - Update dedup per `update_id` (Redis `SET NX`, 24 h), with the forward-only `last_update_id` watermark as the Redis-down fallback (ent#934 — the watermark alone dropped out-of-order deliveries)
  - Bot token values never logged
- **Flow**: `docs/memory/feature-flows/telegram-integration.md`
- **Future Phases**:
  - Phase 2: Voice transcription (Whisper API), notification forwarding
  - Phase 3: Inline keyboards for approve/reject, deep links with start parameters

### 15.1e Telegram Group Chat Support (TGRAM-GROUP)
- **Status**: ✅ Complete (2026-04-11)
- **Requirement ID**: TGRAM-GROUP
- **Priority**: P2
- **Description**: Agents participate in Telegram group chats. Bots respond to @mentions and direct replies in groups. Per-group configuration for trigger mode and welcome messages.
- **Key Features**:
  - Group message handling: respond to @mentions of bot username in message entities
  - Reply-to-bot detection: respond when user replies to bot's own messages
  - Configurable trigger mode per group: "mention" (default, @mention-only), "all" (all messages), or "observe" (all messages but agent can return `[NO_REPLY]` to skip responding)
  - Sender identity context in group messages: `[Group: title] [From: @username (Name)]` prefix so agent knows who is speaking
  - New member welcome messages: configurable text with {name} placeholder
  - Auto-created group configs on first interaction (no manual setup required)
  - Bot added/removed from group detection via `my_chat_member` update events
  - User join/leave detection via `chat_member` events (requires bot admin in group)
  - Group turns read only the group's own per-chat session — never DM history (superseded the original "fresh context per group message" rule; see TGRAM-GROUP-CTX, §15.1e-ctx)
  - Silent rate limit drops in groups (no error messages visible to all members)
  - Mention text stripped from agent input for cleaner prompts
  - Commands support @botname suffix in groups (e.g., `/help@mybot`)
  - Uses modern Telegram `reply_parameters` API for threaded replies
  - In-flight status indicator (ent#264, §15.1h) acks only @mention/reply-triggered turns and `all`-trigger-mode groups; observe-mode un-mentioned turns get typing only (a visible reaction would reveal a silently-observing bot and spam the group)
- **Database Tables**:
  - `telegram_group_configs` — Per-group settings (binding_id, chat_id, trigger_mode, welcome_enabled, welcome_text, is_active)
- **API Endpoints**:
  - `GET /api/agents/{name}/telegram/groups` — List group configs
  - `PUT /api/agents/{name}/telegram/groups/{id}` — Update group config (trigger mode, welcome settings)
  - `DELETE /api/agents/{name}/telegram/groups/{id}` — Remove group config (deactivates)
  - `POST /api/agents/{name}/telegram/groups/{chat_id}/messages` — Proactive group messaging (rate limited: 10/hr/group, 100/hr/agent by default — admin-configurable, #1609)
- **MCP Tools**:
  - `list_channel_groups` — List Telegram groups the agent is connected to
  - `send_group_message` — Send proactive message to a group (supports Telegram HTML, max 4096 chars)
- **Webhook Changes**:
  - `allowed_updates` now includes `["message", "my_chat_member", "chat_member"]`
- **Security**:
  - Same webhook auth (URL secret + header token) — no new attack surface
  - Group membership not re-verified per message (documented limitation)
  - Bot loop prevention inherited from TGRAM-001 (`is_bot` check)
- **Frontend**: TelegramChannelPanel extended with group list, trigger mode radio, welcome message config
- **Flow**: `docs/memory/feature-flows/telegram-integration.md`

### 15.1e-ctx Telegram Group Conversation Context (TGRAM-GROUP-CTX — ent#600)
- **Status**: 🔨 In Progress (2026-09-11)
- **Requirement ID**: TGRAM-GROUP-CTX
- **Priority**: P1
- **Description**: In a Telegram group the agent still *speaks* only per the group's trigger mode, but it *knows* the group's recent conversation when it does. Un-tagged messages the bot receives are recorded as attributed context without spending an agent turn; a tagged turn is answered with that bounded history. Replaces TGRAM-GROUP's "fresh context per group message" rule — the reason for that rule (DM history must never reach a group reply) is preserved by construction, because the group's context lives in its own session.
- **Key Features**:
  - Group sessions are keyed per chat (`{bot_id}:group:{chat_id}`, plus `:topic:{message_thread_id}` in forum supergroups), not per sender. DMs keep their per-user key; nothing from a DM or another group can appear in a group reply.
  - In `mention` mode an un-tagged group message is **observed**: persisted to the group session with its speaker label, never executed — no reply, no typing, no reaction, no rate-limit charge. Bare `/commands` are neither executed nor recorded; a command addressed to the bot (`/reset@bot`) counts as tagged.
  - Every group turn (mention / all / observe) is built as sender identity + a bounded, attributed "recent group conversation" block (default 40 messages within 24 h; `[NO_REPLY]` turns skipped; lines clamped) + the tagged message. The tagged user turn is persisted *before* execution so stored order matches what the group saw. Observed history is untrusted third-party input and is rendered inside a delimited block with sanitized labels.
  - Zero-config slice: a tagged message that replies to someone else's message carries `[Replying to <name>: "<quote>"]` — works with Privacy Mode on.
  - Proactive `send_group_message` broadcasts now land in the same group session, closing #1649's "agent can't recall its own broadcast" limitation.
  - Per-group `context_enabled` (default ON; owner-editable via the existing group PUT + panel toggle; human-only). OFF ⇒ nothing about the group is recorded — no observed messages, no tagged turns or replies, no broadcasts — and group turns run with fresh context (sender identity + reply quote + the message). Switching OFF also deletes what was recorded (the chat's session and its forum-topic sessions), so switching back ON starts from an empty history. Not required config.
  - Storage bound: a group session is pruned to its newest 500 rows each time its message count crosses a multiple of 50, on every group write path (observed messages, tagged turns, `all`/`observe` turns). Bounds are env-overridable (`TELEGRAM_GROUP_CONTEXT_MAX_MESSAGES`, `TELEGRAM_GROUP_CONTEXT_MAX_AGE_HOURS`).
  - Honest status per group: `context_status` ∈ `all_messages` (an un-tagged message has reached the bot here) / `tagged_only` (getMe reports Privacy Mode on; hint names `/setprivacy` → Disable, re-add the bot, or make it a group admin) / `unconfirmed` (Privacy Mode off or unknown, nothing un-tagged seen yet; hint names re-add / Verify) / `off` (toggle off). `can_read_all_group_messages` is refreshed from `getMe` at connect, at Verify, and when the bot is added to a group.
  - Graceful degradation: with Privacy Mode on the bot never receives un-tagged messages, so behaviour is exactly TGRAM-GROUP's.
- **Database Changes** (dual-track: `telegram_group_context` + Alembic `0079_telegram_group_context`; all additive, nullable/defaulted):
  - `telegram_bindings.can_read_all_group_messages INTEGER` (NULL = never checked)
  - `telegram_group_configs.last_untagged_seen_at TEXT`, `telegram_group_configs.context_enabled INTEGER DEFAULT 1`
- **API Changes**: `GET /api/agents/{name}/telegram/groups` items gain `context_enabled`, `context_status`, `context_hint`, `last_untagged_seen_at`; `PUT …/groups/{id}` accepts `context_enabled`. MCP `list_channel_groups` passes `context_status` through (Invariant #13).
- **Known limitations**: no backfill — context starts when the bot can see messages; a group locked by `group_auth_mode=any_verified` records nothing until unlocked; ent#265 completion reports are not written into group context; `/reset@bot` by any member clears the group's shared context.
- **Journey**: J14 (`tests/journeys/catalog.yaml`, `built: no`)
- **Flow**: `docs/memory/feature-flows/telegram-integration.md` → Group Conversation Context

### 15.1h Channel Completion Report-Back (CHANNEL-REPORT — ent#224 Slack, ent#265 Telegram)
- **Status**: ✅ Slack (2026-07, ent#224) · ✅ Telegram (2026-07, ent#265)
- **Priority**: P1
- **Description**: A long-running or **delegated** task whose work started from a channel reports its terminal (success AND failure — a silent failure is the bug this closes) back to the originating chat/thread. A direct channel turn is answered inline by the adapter; the reporter covers the executions that *inherited* their channel context (A→B delegation, background /task work).
- **Generic mechanism** (`services/channel_completion_report.py`):
  - **Inherited-context-only / no-double-post rule**: report ONLY when the execution's `triggered_by` is NOT a channel trigger (`slack`/`telegram`/`whatsapp`) — an inline turn was already answered by the adapter. This single condition is the no-spam guarantee; never weaken it.
  - **Context is persisted on the row at /task creation (ent#265 D0)**: `create_task_execution_and_activities` resolves `_inherited_channel_context(parent_execution_id)` and writes `source_channel`/`_chat_id`/`_thread`/`_agent` onto the child row itself (the former `run_async_task` → `execute_task(source_channel=…)` threading was dead code — `execute_task` writes channel columns only in its no-`execution_id` creation branch). A **provenance guard** gates inheritance, keyed on the **authenticated principal** (never the raw `X-Source-Agent` header — unvalidated client input for a human caller, since the SELF-EXEC-001 spoof guard only fires for agent-scoped keys): an agent-scoped caller must BE the parent's executing agent; a human caller must OWN the parent's agent (or be admin — writing into a channel chat is a proactive-send capability, and every other proactive surface is owner-gated); a connector key never inherits. Failure → no inheritance (never someone else's chat).
  - **Binding-agent resolution (ent#265 D1)**: consent + bot token evaluate against `binding_agent = row.source_channel_agent or row.agent_name` for BOTH channels — the bot the user actually addressed delivers (on Telegram no other bot even *can* deliver the DM); transitive across A→B→C. NULL column (direct/legacy rows) = the executing agent, byte-identical legacy behavior. Attribution stays with the EXECUTING agent (Slack `username=`; Telegram head-line suffix when it differs — no per-message sender name).
  - **Terminal chokepoints**: `apply_result` success + failure branches (the failure branch is the ent#265 D3 fix — it previously emitted the #1578 event but never the report) and `_write_terminal_and_gate` (timeout/budget/crash), all CAS-won-only, fire-and-forget, never-raise. CANCELLED envelopes report uniformly.
  - **At-most-once**: `effect_guard("channel_completion_report", {channel, chat_id, thread}, execution_id, agent_name=row.agent_name)` (#1084) — identity is the resolved destination, never the generated body; the guard's `agent_name` is ALWAYS the executing agent (a binding-agent passthrough fail-opens resolution and silently disarms dedup). A failed send claims completed (at-most-once bias; never blind-retry an ambiguous send).
  - **Sanitize-before-truncate**: `_summarize` credential-sanitises over a 2× window before capping at 2800 chars (the #1578 emit-chokepoint rule — every egress surface).
  - **D10 structure**: per-channel resolver dispatch map; `SUPPORTED_CHANNELS` derives from it — a WhatsApp leg is additive.
- **MCP caller contract (#3232)** — how `chat_with_agent` and every dedicated `chat_with_<agent>` tool carry the parent (`src/mcp-server/src/tools/chat.ts::resolveReportBack`, one decision per call):
  - **Async dispatches report back by default.** An async delegation — `parallel=true, async=true`, or a sequential call the #946 pull pilot routes as a `/task` — sends the caller's turn as `parent_execution_id` with no argument, whenever the platform's `X-Trinity-Execution-Id` header (#2392) names a real turn (not `manual`, not absent). The caller's turn usually ends with the receipt, so the child's note is the only way the person hears the outcome. The default is tied to the dispatch, not to the receipt: an error from the call does not mean nothing will post, because the run may have started.
  - **Opt-out:** a typed `execution_id="manual"` sends no parent and adds no result fields. It does not change the turn header the MCP server forwards (`callerTurn`, read by the skill gate and pull-mode refusals).
  - **Self-task with `inject_result=true` is excluded from the default**: the agent already named a destination (its own chat session). A typed id still opts it in, and both deliveries happen.
  - **Sync stays opt-in.** A `parallel=true` sync call carries a parent only when the agent passes `execution_id`; the caller answers inline, so a default would double-post. A sync call that falls through to `queued_timeout` still reports at its end.
  - **Which id goes out:** the header turn wins over a typed id (a resumed session can copy a stale one); with no header the typed id is sent only if it passes the header's own format check (`isWellFormedExecutionId`). A typed `manual` or a malformed typed id is never forwarded.
  - **Sequential `/chat` is armed after the fact (#3295)**: `ChatMessageRequest` still has no parent field and the row is still created without `source_channel*`. The MCP server defaults the route on like the async ones, but sends the parent only when the call ends in a `queued_timeout` receipt (its own abort, a 409 in-flight replay, or the backend's 504 recovered through the same execution lookup) — `POST /api/agents/{name}/executions/{execution_id}/report-back` `{parent_execution_id}`, own 2 s deadline (`MCP_REPORT_BACK_ARM_TIMEOUT_MS`), never throws. `chat_execution_service.arm_chat_report_back` admits only the row's own dispatcher (agent key = `source_agent_name`, person = `source_user_id`; connector 403; a missing, foreign or not-dispatched row is one uniform 404), only a `/chat` row (`triggered_by` ∈ agent/mcp/chat), inherits through the unchanged `_inherited_channel_context`, stamps with ent#498's add-only `stamp_execution_channel_context`, re-reads and spawns the report itself if the row is already terminal. The push `/chat` terminals spawn `spawn_completion_report` on a CAS-won write (no-op unless armed). An inline reply is never armed: default-armed → no fields; typed → `off`/`answered_inline`. A receipt the backend refused to arm → `off`/`not_armed` (also `agent_busy` with a typed id). `report_completion` reads the row fresh + `effect_guard` ⇒ exactly once in either order of stamp vs terminal.
  - **Result fields:** when a parent is sent, the tool result carries `report_back: "requested"` (plus an informational `report_back_note` on default-armed calls); an opted-in call that cannot carry one says `report_back: "off"` with `report_back_reason` (`disabled` > `manual_session` > `invalid_execution_id`; on the sequential route the outcome adds `answered_inline` / `not_armed`, #3295) and a future-only note, left off `queued_timeout` / `agent_busy` results. Gate results, depth refusals and thrown errors are never touched. `requested` means a parent was sent, not that a note will land.
  - **Kill switch:** `MCP_REPORT_BACK_ENABLED=false` (mcp-server env, default `true`) stops every parent, default and typed; default-armed results then carry no fields, so receipts are byte-identical to the pre-#3232 shape.
  - The parent is **not** part of the idempotency key (Invariant #18). The ent#265 provenance guard stays the only gate on inheritance; the header is not a trust boundary.
  - **Chains post once per async hop**: A (channel turn) → B async inherits; B → C async inherits from B's row; the thread gets B's note and later C's. B can pass `execution_id="manual"`.
  - Delivery stays best-effort: per-channel consent, a missing binding or token, or a failed send suppresses the note.
- **Per-channel consent units**:
  - **Slack**: channel-binding `allow_proactive` (ent#223); no binding / no consent → suppress.
  - **Telegram group**: `telegram_group_configs.allow_proactive` (INTEGER DEFAULT 1 — allow for existing AND new groups; opt-out mute via the "Completion reports" toggle in TelegramChannelPanel; human-only PUT arm — `assert_person`: only a signed-in session or the person's own `user` key passes, and every machine principal is refused; trigger mode and welcome on the same route stay agent-callable). Requires `is_active` too.
  - **Telegram DM**: **consent-by-construction** — a chat link exists only because the user personally cold-started the bot (Telegram's own cold-DM prohibition is the transport guarantee); a block surfaces as a 403 the send handles as a logged no-op.
  - Unknown Telegram destination (no group config, no chat link) → suppress with log — never fire a send destined to fail.
  - **Two DM consent regimes (deliberate)**: reporting on *user-initiated work* is the deferred sibling of the inline reply and needs no flag; *agent-initiated outreach* (#321 proactive messaging) keeps its own `agent_sharing.allow_proactive` per-recipient consent. The #321 flag is NOT honored as DM report revocation — it cannot distinguish "explicitly revoked" from "never opted in" (default 0), so honoring it would kill the flagship delegated-DM case for every verified shared user. A future unified consent model inherits this rationale.
- **Rendering (Telegram)**: pre-escape `&`/`<`/`>` → `_markdown_to_html` → re-cap at 4096 (entity expansion; "message too long" is a 400 the parse-fallback doesn't catch); thread = the triggering `message_id`, passed as `reply_parameters` when numeric, DMs anchored too, `allow_sending_without_reply` makes a deleted original safe.
- **Database**: `schedule_executions.source_channel_agent TEXT` (nullable; `AgentRef` KEEP — rename cascades, #772 90-day sweep is retention); `telegram_group_configs.allow_proactive INTEGER DEFAULT 1`. Dual-track migration (SQLite `channel_report_back_columns` + Alembic `0031_channel_report_back`).
- **Known limits (v1)**: lease-reaper/bulk-sweep and operator-terminate (Path B) terminals don't report; a child closed by backend shutdown (the `task_execution_service.py` CancelledError terminal) or by the cleanup service's stale-execution and stale-slot sweeps writes `failed` with no report, so a hung or orphaned child fails silently; a sequential `/chat` delegation reports only when its caller got a receipt (#3295) — an arm request lost between the MCP server and the backend leaves the receipt saying `requested` with nothing posted; a delegated `/task` whose message needs a skill-gate approval never reports: the gate fires before the row is created, so nothing is inherited, and the approved run is re-created from the frozen dispatch, which carries no `source_channel*` (#3232, follow-up); an MCP delegation that repeats a byte-identical earlier one within 24 h is an idempotent replay of the first run (the backend returns before inheritance), so no new child is created and any report goes to the first call's thread — under the async default the replayed receipt still says `requested` (#3296; fix belongs to ent#566's intent key); a restart mid-inline-turn loses the inline reply and reports nothing (F7); a late token-gated FAILED→SUCCESS resurrection replays the guard — no corrective ✅ (correct at-most-once); MCP and REST `fan_out` send no parent (`FanOutRequest` has no parent field), so fan-out children never inherit a conversation and never report (#3232, follow-up) — were they to, fan-out = one report per child execution (per-execution identity — no persisted parent key); pre-migration rows with NULL chat context suppress; Telegram forum topics not threaded (inbound never captures `message_thread_id`); no channel-history persistence of the report.
- **Deliberate scope cut**: the proactive group-send endpoint (`POST …/telegram/groups/{chat_id}/messages`) is NOT gated on `allow_proactive` here (ent#223 did gate Slack's) — with default 1 the eventual coherence gate is a no-op for un-toggled groups; follow-up issue filed at ship time.
- **Flow**: `docs/memory/feature-flows/channel-completion-report.md`

### 15.1i Telegram In-Progress Status Indicator (TGRAM-PROGRESS)
- **Status**: ✅ Implemented (2026-07-30)
- **Requirement ID**: TGRAM-PROGRESS
- **Priority**: P2
- **Issue**: trinity-enterprise#264
- **Description**: While a Telegram-triggered execution runs (minutes to hours under TIMEOUT-001), the user gets live feedback instead of silence: an immediate 👀 reaction ack on the triggering message at dispatch, the existing one-shot typing garnish, and — once the run crosses a 30s threshold — an elapsed-time placeholder message ("⏳ Working on it — N min elapsed · updated HH:MM UTC") maintained via `editMessageText` on a 60s cadence and resolved (deleted; fallback edited to a neutral terminal line) at every terminal.
- **Key Features**:
  - Channel-agnostic start/progress/resolve seam: the router owns a per-turn driver task ticking a new default-no-op `ChannelAdapter.indicate_progress(message, elapsed_seconds)` hook; adapters declare capability via `progress_threshold_seconds` (`None` ⇒ driver never armed — Slack/WhatsApp/VoIP behave byte-identically; ent#228 later implements only the hook, not the loop)
  - All per-turn indicator state rides `NormalizedMessage.metadata` (the adapter is a long-lived shared singleton handling concurrent turns — no unkeyed adapter state, no cleanup protocol; state dies with the turn)
  - Honest status (dispatch/terminal-hook driven, never a lying timer): the driver is cancelled AND awaited-dead before `indicate_done` at all three router terminals (success / failed-or-cancelled / exception — timeout surfaces as `failed`), so a tick can never edit the placeholder after it is deleted; a `finally` backstop cancels a still-armed driver on unexpected raises outside the terminals
  - Resolve-vs-first-send race closed by construction: the first placeholder send runs as a shielded future that records the Telegram `message_id` into metadata **inside the future itself**; the resolve path awaits the in-flight send (bounded) before `indicate_done`, so the delete always sees the id
  - Group gating: reaction + placeholder only for @mention/reply-triggered turns and `all`-trigger-mode groups (the bot replies to everything there — excluding them would recreate the zero-feedback problem); observe-mode turns get typing only, so the indicator never reveals a silently-observing bot
  - Self-dating placeholder text (`· updated HH:MM UTC`) — a restart-stranded placeholder dates itself instead of lying forever
  - Static template text only: the placeholder/edit text is built solely from the elapsed-time template — no agent response or error content at this egress (no sanitizer needed; ent#224 class closed by construction)
  - Degradation ladder: reaction fails (per-chat disabled / permissions / old chats → 400) → typing + placeholder still work; two consecutive failed progress HTTP attempts (placeholder sends, edits, timeouts alike) set a per-turn degraded flag that stops all further progress HTTP; the turn itself is NEVER failed by indicator code (every hook body fail-soft at its boundary)
  - Rate-limit aware: one 429 retry honoring `retry_after` (capped 30s) on placeholder send/edit; "message is not modified" treated as success; 👀 reaction is single-attempt (a missed reaction is cosmetic); edit cadence 60s is well under the ≈1 msg/s per-chat budget
  - Terminal reaction is CLEARED at every terminal — no success-👍 swap (✅ is not in Telegram's allowed bot reaction set; a split success/failure emoji semantics lies on edge cases; the reply itself is the completion signal)
  - Per-binding toggle, default ON including existing bindings (migration column default): NULL/missing reads as **enabled** via the Python-side `v is None or v != 0` predicate (never SQL — `NULL != 0` is NULL); only an explicit `0` disables; toggle reads are per-turn, so a flip takes effect on the NEXT turn (documented behavior)
- **Database Changes**:
  - `telegram_bindings.progress_indicator_enabled INTEGER DEFAULT 1` — dual-track migration (SQLite `telegram_progress_indicator` in `db/migrations.py` + Alembic `0031_telegram_progress_indicator`), plus `db/schema.py` / `db/tables.py` DDL parity
- **API Endpoints**:
  - `PUT /api/agents/{name}/telegram/progress-indicator` — **`Depends(require_person)`** (human-only: only a signed-in session or the person's own `user` key passes, and every machine principal is refused before the ownership lookup — ent#223 lesson) + owner-only (`OwnedAgentByName`); body `{enabled: bool}`; 404 when no binding exists (mirrors `PUT /voip/enabled` — toggling never requires re-entering the bot token)
  - `GET /api/agents/{name}/telegram` — response gains `progress_indicator_enabled` (null when unconfigured); endpoint hardened to `AuthorizedAgentByName` (see §15.1c Security)
- **Frontend**: `TelegramChannelPanel.vue` — "In-progress status indicator" switch in the configured-state block (optimistic flip, revert on error, dark-mode aware)
- **Known residuals**:
  - Backend restart mid-run strands the reaction/placeholder (same accepted class as Slack's stranded ⏳; the UTC stamp self-dates the stale placeholder) — no persistence engineering
  - The resolve-path settle of an in-flight first placeholder send is **bounded at 10s** — a first send that exceeds it (e.g. a 429 `retry_after` ≥ 10s on that exact send) is abandoned and can still strand a placeholder (same accepted class; the UTC stamp self-dates it)
  - The driver is bound to the inline channel execution path (`execute_task` awaited in-process; channel triggers are not in `ASYNC_DISPATCH_ELIGIBLE_TRIGGERS`). If #1081 pull-mode / #1083 async dispatch ever move channel triggers off the inline path, the in-process driver silently never resolves — the successor is the durable terminal-event seam (`source_channel*` columns + #1578 completion events, the ent#265 rails); the `indicate_progress` hook API survives that migration, only the router ticker moves
- **Flow**: `docs/memory/feature-flows/telegram-integration.md`

### 15.1j Google Chat Incoming Webhooks (GCHAT-WEBHOOK)
- **Status**: 🚧 In review
- **Requirement ID**: GCHAT-WEBHOOK
- **Priority**: P2
- **Description**: An agent posts into Google Chat spaces through per-agent, named incoming webhooks. One-way by design: a webhook can only post, so replies in Chat never reach the agent; anything that needs a person links back to the Trinity page where it is answered. Not a `ChannelAdapter` (Invariant #9 governs conversational channels with an inbound leg; this channel has none).
- **Requirements**:
  - **Binding**: per agent, up to 10 named bindings (`[a-z0-9-]`, 40 chars). The webhook URL is a credential (its `key` and `token` let anyone post): stored only inside an AES-256-GCM envelope (`google_chat_webhooks.webhook_url_encrypted`, Invariant #12), shown only masked (space plus the token's last four characters), never logged (an httpx/httpcore log filter redacts it), and never echoed in an error (a refusal carries the HTTP status only).
  - **SSRF guard**: only `https://chat.googleapis.com/v1/spaces/<space>/messages?key=…&token=…` is accepted — exact host, port 443, no userinfo, no fragment, no other query parameters; the client rebuilds the URL from its parts and never follows redirects.
  - **Rate limits**: posts are paced to one per second per space (Google's per-space limit), a 429 is retried with `Retry-After` (or exponential) backoff up to three attempts, and a persistent 429 surfaces as 429 with `Retry-After`. Agent posts are capped at 100/hour/agent and 20/minute/binding; operator-queue notices at 30/hour/binding.
  - **Message prefix**: an optional one-line label per binding (default empty, at most 100 characters), prepended to every post, including cards and follow-ups — e.g. `[Please ignore - Trinity testing]`.
  - **Test**: a human-only Test action posts a message that says it is a test and asks the space to ignore it.
  - **Agent post**: MCP `send_group_message` with `channel_type: "google_chat_webhook"` (`chat_id` = binding name, `thread_ts` = thread key → `threadKey` + `messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD`), gated by `send_group_message` tool access and the ent#665 idempotency key, like every channel send. `list_channel_groups` lists binding names and spaces, never a URL.
  - **Deep links**: a post that needs a person names the operator-queue item (`answer_item_id`, a pending item of the same agent) and becomes a cardsV2 card with one "Answer in Trinity" button that opens THAT item, plus a plain-text fallback carrying the same URL. The URL is built from `FRONTEND_URL` only (never a hard-coded host; unset → no button, the text says where to answer): `/operations?tab=needs-response&item=<id>`, or `/workspace/inbox?item=ask:<id>` for an item addressed to people. Informational posts get no answer button; a run link is an "Open in Trinity" button.
  - **Operator-queue notices**: per binding, `notify_min_priority` (off by default; low/medium/high/critical). A new pending item at or above it is posted (card + fallback) in thread `trinity-oq-<id>`; when it ends, a follow-up in the same thread says "Answered", "Resolved" or "Expired" (never who ended it, #715; a row about a person gets none), without a button. Fire-and-forget: a Chat failure is recorded on the binding, never on the queue.
  - **Routes**: GET list (person), PUT create/settings (`require_interactive`), DELETE and Test (person), GET targets and POST messages (agent-callable uses of the grant).
  - **Frontend**: Sharing tab → Channels → Google Chat (`GoogleChatWebhooksPanel.vue`); Operations opens `?item=<id>`.
  - **Migrations**: SQLite `google_chat_webhooks` + Alembic `0128_google_chat_webhooks`.

### 15.1g Webhook Triggers for Agent Schedules (WEBHOOK-001)
- **Status**: ✅ Implemented (2026-04-24)
- **Requirement ID**: WEBHOOK-001
- **Priority**: P1
- **Issue**: #291
- **Description**: Each agent schedule can optionally expose a public webhook URL so that external systems (CI/CD pipelines, CRMs, monitoring tools) can trigger schedule executions via a simple HTTP POST — no Trinity account or JWT required. Authentication is provided by a 256-bit opaque token embedded in the URL.
- **Key Features**:
  - Public trigger endpoint `POST /api/webhooks/{token}` — no JWT; returns 202 Accepted immediately
  - JWT-auth management endpoints to generate, inspect, and revoke webhook tokens per schedule
  - Token rotation: calling `POST .../webhook` again generates a new token and instantly invalidates the old URL
  - Rate limiting: 10 calls / 60 s per token (Redis-backed, fail-open on Redis unavailability)
  - Optional `context` field (max 4000 chars) appended to schedule message with framing wrapper to reduce prompt injection surface
  - All trigger events audit-logged with `triggered_by="webhook"` in execution records
  - O(1) token lookup via partial unique index on `agent_schedules.webhook_token`
  - **Creation gated on a live owning agent (#1445)**: schedule creation and webhook generation are rejected (fail-loud **404**) when the agent has no live `agent_ownership` row (`deleted_at IS NULL`); non-owners get a uniform **403** regardless of existence (no enumeration oracle). Guarantees a webhook token always resolves to a schedule of a live agent — no orphan schedules whose tokens 404 at trigger time under the #1423 soft-delete-aware token lookup
- **Database Changes**:
  - `agent_schedules.webhook_token TEXT` — nullable 43-char urlsafe token
  - `agent_schedules.webhook_enabled INTEGER DEFAULT 0`
  - `CREATE UNIQUE INDEX idx_schedules_webhook_token ON agent_schedules(webhook_token) WHERE webhook_token IS NOT NULL`
- **API Endpoints**:
  - `POST /api/webhooks/{token}` — public trigger (no auth)
  - `POST /api/agents/{name}/schedules/{id}/webhook` — generate/rotate token
  - `GET /api/agents/{name}/schedules/{id}/webhook` — get status and URL
  - `DELETE /api/agents/{name}/schedules/{id}/webhook` — revoke token
- **Security**:
  - Token: `secrets.token_urlsafe(32)` (256-bit entropy); stored plaintext (it is the credential, not a password)
  - Token format validated by regex before DB lookup to prevent injection
  - Rate limit keyed per token (not per IP) — matches the threat model of a shared trigger URL
  - `Retry-After` header included in 429 responses
  - Context field length-capped and framed as data, not instructions
- **No UI in Phase 1**: webhook URL returned in management endpoint response; no SchedulesPanel widget yet
- **Flow**: `docs/memory/feature-flows/webhook-triggers.md`

### 15.1f WhatsApp via Twilio (WHATSAPP-001)
- **Status**: 🚧 Phase 1 MVP (2026-04-22)
- **Requirement ID**: WHATSAPP-001
- **Priority**: P2
- **Issue**: #299
- **Description**: Per-agent WhatsApp integration via Twilio's Programmable Messaging API. Each agent owner brings their own Twilio account + WhatsApp sender number — no platform-level Twilio account required. Extends the `ChannelAdapter` abstraction from SLACK-002.
- **Phase 1 (shipped — this PR)**:
  - Direct-message chat: inbound via Twilio webhook → agent → outbound via Twilio REST (`POST /Messages.json`)
  - Frontend: `WhatsAppChannelPanel.vue` in Agent Detail → **Settings › Channels** (connect form with AccountSid/AuthToken/from-number, sandbox detection, copy-webhook-URL button, disconnect/verify)
  - Credentials: AuthToken encrypted AES-256-GCM via `CredentialEncryptionService`; AccountSid plaintext (public identifier)
  - Webhook: dual-factor auth — URL `webhook_secret` routes to binding, `X-Twilio-Signature` HMAC-SHA1 validated via `twilio.request_validator.RequestValidator` (handles Twilio's empty-param inclusion gotcha)
  - Dedup by `MessageSid` (2048-entry in-memory ring) to absorb Twilio retries
  - Media inbound via Twilio-hosted URLs with HTTP Basic auth. Any type is **fetched**, but **images** (vision blocks) and text/CSV/JSON documents (plus PDFs only with `ALLOW_PDF_UPLOADS=true`) reach the agent — `upload_service.UNSUPPORTED_MIMES` rejects `audio/`, `video/` and non-ZIP archives channel-agnostically, so a voice note surfaces as `"— unsupported format"` (a deliberate policy gate, not a download failure). SSRF-gated two-tier — the credentialed source hop stays `*.twilio.com`, validated redirect targets also allow `*.twiliocdn.com` (Twilio's media CDN, #1932); `follow_redirects=False` with every hop re-validated against the allowlist before it is issued (bounded follow budget)
  - Message splitting at 1600-char Twilio WhatsApp limit (paragraph → sentence → word boundaries)
  - Sandbox auto-detection from well-known number `whatsapp:+14155238886`
  - Empty TwiML (`<Response/>`) returned to Twilio ack; response delivered asynchronously via REST (no TwiML body response path)
- **Phase 2 (deferred)**:
  - `#311` unified access control: `/login <email>` command flow, verified-email gate, `access_requests` pipeline (schema columns `verified_email`/`verified_at` shipped up-front so Phase 2 is application-only)
- **Phase 3 (partial)**:
  - **Outbound media attachments (shipped — #1315)**: `WhatsAppAdapter.send_response` delivers `ChannelResponse.files` as Twilio `MediaUrl` attachments — one message per file (WhatsApp permits a single media per message), text sent first. Each file is persisted to FILES-001 storage via `create_share_from_bytes` and handed to Twilio as its public `?sig=` URL (Twilio fetches it server-side). Gated on the per-agent `file_sharing_enabled` toggle. Short 1h share TTL (the cleanup-service reaper purges expired shares). Graceful text-link fallback when `public_chat_url` is unset/non-HTTPS, the MIME is unsupported, or the file exceeds WhatsApp caps (image/audio/video ≈5 MB, documents ≈16 MB) — never silently dropped.
- **Phase 3 (deferred)**:
  - SMS on the same Twilio binding (drop `whatsapp:` prefix)
  - Message templates for outbound-first conversations outside the 24h customer-service window (Twilio Content Builder)
  - Interactive buttons and list messages (Twilio Content API)
  - Voice-note transcription (Whisper API)
  - Promoting FILES-001 share URLs already present in `response.text` to `MediaUrl` (#1315 option b)
- **Out of scope**:
  - WhatsApp group chats — not supported by Twilio's WhatsApp API
  - Meta Cloud API direct integration — future alternative; not this PR
- **Database Tables**:
  - `whatsapp_bindings` — One Twilio sender per agent (account_sid, auth_token_encrypted, from_number, messaging_service_sid, is_sandbox, webhook_secret, webhook_url, created_by)
  - `whatsapp_chat_links` — WhatsApp phone → session map (binding_id, wa_user_phone, wa_user_name, verified_email, verified_at, message_count)
- **API Endpoints**:
  - `POST /api/whatsapp/webhook/{webhook_secret}` — Twilio inbound webhook (HMAC-SHA1 validated)
  - `GET /api/agents/{name}/whatsapp` — Binding status (includes computed webhook URL + warning)
  - `PUT /api/agents/{name}/whatsapp` — Configure credentials (validates via Twilio Account fetch)
  - `DELETE /api/agents/{name}/whatsapp` — Remove binding (cascades to chat_links)
  - `POST /api/agents/{name}/whatsapp/test` — Verify credentials / send test message
- **Security**:
  - AuthToken AES-256-GCM encrypted at rest; never logged in full
  - Webhook signature verification via `twilio>=9.10.5` `RequestValidator` (constant-time compare)
  - SSRF allowlist on media downloads (#1932): the credentialed source hop is `*.twilio.com` only; a 30x is followed only to a re-validated `*.twilio.com`/`*.twiliocdn.com` target, always without auth. `s3-external-1.amazonaws.com` is deliberately excluded (path-style ⇒ allowlisting it admits arbitrary buckets)
  - Phone number masking in logs: `whatsapp:+141***5309`
  - Unknown webhook secrets return 200 empty TwiML (no binding-existence oracle)
  - Rate limiting via `ChannelMessageRouter` defaults (30 msg/min per sender)
  - Webhook auth requires uvicorn `--proxy-headers --forwarded-allow-ips='*'` so `request.url` reconstructs correctly behind Cloudflare Tunnel + nginx (shipped in this PR's `docker/backend/Dockerfile`)
- **Deployment prerequisite**:
  - Cloudflare Tunnel ingress rules must route `/api/whatsapp/webhook/*` to the frontend service (manual dashboard step — see `docs/requirements/PUBLIC_EXTERNAL_ACCESS_SETUP.md`)
- **Dependencies**:
  - `twilio==9.10.5` — used only for `RequestValidator` (signature verification); outbound send stays in `httpx` matching the Telegram pattern
- **Flow**: `docs/memory/feature-flows/whatsapp-integration.md`

### 15.1k Google Chat App, two-way (GCHAT-001)
- **Status**: 🚧 Phase 1 (2026-12)
- **Requirement ID**: GCHAT-001
- **Priority**: P2
- **Description**: Two-way Google Chat for an agent, with the same shape as the Telegram and Slack channels: people talk to the agent in Google Chat — by @mentioning the app in a space, by replying in the thread of a message the agent posted, or in a direct message — and the agent answers in the same thread. The agent can also post into a configured space (for example an alerts space) as the Chat app, and replies in that message's thread continue the same conversation. Extends the `ChannelAdapter` abstraction (Invariant #9).
- **Binding model**: **one Google Chat binding per agent** (the Telegram model, not Slack's workspace + channel table). Each binding is its own Chat app, so the app's name and avatar are the agent's identity, and the app's Pub/Sub subscription is the routing key — every event pulled from a binding's subscription belongs to that binding's agent. A subscription may be bound to one agent only (409 otherwise). The per-binding **space allow-list** is the routing guard: a space that is not listed is refused even though the app was added to it.
- **Transport (primary) — outbound only**: installs with no inbound internet are first-class. The Chat app is configured with a **Cloud Pub/Sub connection**; Trinity **pulls** the subscription over the Pub/Sub REST API (`projects.subscriptions.pull` + `acknowledge`) and replies over the Chat REST API (`spaces.messages.create` with `thread.name` and `messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD`). It authenticates as a Google service account: an RS256 JWT bearer grant signed with the service-account key (scopes `chat.bot` + `pubsub`), signed with the `cryptography` package already in the backend image — no new dependency.
- **Transport (HTTP endpoint mode)**: not built in phase 1. The seam is documented (`adapters/transports/google_chat_pubsub.py` docstring): an HTTP transport would verify Google's signed bearer token (issuer `chat@system.gserviceaccount.com`, audience = the configured project number or endpoint URL) and hand the same decoded event to the same adapter.
- **Events**: `MESSAGE` (DM, @mention, slash-command-free text), `ADDED_TO_SPACE` and `REMOVED_FROM_SPACE` (logged and audited, no turn). Both the Chat interaction-event format and the Workspace add-on envelope (`chat.messagePayload`) decode to the same event. A Workspace Events API `google.workspace.chat.message.v1.created` CloudEvent on the same subscription is accepted **only** in a thread the agent is already part of, so an un-mentioned reply in an alert thread can reach the agent when the operator adds that subscription; Google itself delivers only @mentions and DMs to a Chat app.
- **Threads → sessions**: a space message's session key is `<space>:<thread>` (sender dropped, like Slack #903), so every reply in one thread continues one conversation; a DM's key is `<space>:dm:<sender>`. An agent-posted message records itself in the session of its own thread, so a reply in that thread sees what the agent posted (#1649 semantics).
- **Loop and abuse guards**: messages whose sender is a bot (including the app itself) are dropped. Allow-listing: only configured spaces; DMs only when "Allow direct messages" is on; optionally only senders whose Workspace email is in the binding's email allow-list (a sender with no email is refused when the list is set). Every refusal and every accepted inbound message is written to the audit trail with the sender's email (`authorization` / `google_chat_inbound_*`). The agent's access policy (#311) still applies after the allow-list, using the Google-asserted sender email as the verified email.
- **Exactly-once processing across workers**: the pull loop starts in every uvicorn worker and runs only under a per-binding Redis leader lease (`gchat:pull:leader:<agent>`; fail-open — with Redis down every worker pulls, and the idempotency claim below still holds each message to one turn). Each Chat message is claimed in the durable idempotency store keyed on its message name (`google_chat:<agent>`) before it is handed to the router, and **acked only after that handoff**; a message that fails before the handoff is not acked and Pub/Sub redelivers it. A duplicate delivery, or the same message arriving both as an @mention event and a Workspace Events message, is acked and dropped.
- **Agent posting**: `GET /api/agents/{name}/google-chat/spaces` lists the binding's allowed spaces; `POST /api/agents/{name}/google-chat/messages` posts into an allowed space (optionally into an existing thread). Agents reach both through the existing MCP tools `list_channel_groups` / `send_group_message` with `channel_type: "google_chat"`. Proactive posting needs the binding's "Allow proactive messages" consent (default off, the ent#223 rule), is rate-capped per space and per agent (10 and 100 per hour, code constants in `services/google_chat_binding_service.py`; folding them into the #1609 admin-tunable caps is a follow-up) and honours the ent#665 intent idempotency key. The response carries the posted message's `thread_name` so the agent can post follow-ups into the same thread.
- **Credentials (Invariant #12)**: the service-account key JSON, the subscription and the project id are stored together in one AES-256-GCM envelope in `google_chat_bindings.credentials_encrypted`. The private key is never returned by any route and never logged; only the service-account email, project id and subscription are shown back.
- **Database Tables**: `google_chat_bindings` — one row per agent (`credentials_encrypted`, `allowed_spaces` / `allowed_emails` JSON lists, `allow_direct_messages`, `allow_proactive`, `enabled`, `last_error`, `last_event_at`). SQLite migration `google_chat_bindings` + Alembic `0129_google_chat_bindings`.
- **API Endpoints**:
  - `GET /api/agents/{name}/google-chat` — binding status (person; never returns the key)
  - `PUT /api/agents/{name}/google-chat` — bind the service-account key, project id and subscription (signed-in session; validates the key, mints a token and checks `pubsub.subscriptions.consume` on the subscription with `testIamPermissions`, which consumes nothing)
  - `PUT /api/agents/{name}/google-chat/settings` — allow-lists, DMs, proactive consent, enabled (person)
  - `DELETE /api/agents/{name}/google-chat` — remove the binding (person)
  - `POST /api/agents/{name}/google-chat/test` — re-check credentials; with a `space`, post a test message (person)
  - `GET /api/agents/{name}/google-chat/spaces`, `POST /api/agents/{name}/google-chat/messages` — agent-callable uses (MCP)
- **Frontend**: `GoogleChatChannelPanel.vue`, the "Google Chat app" row in Agent settings → Channels → Messaging.
- **Operator guide**: `docs/user-docs/integrations/google-chat-app.md`.
- **Relation to GCHAT-WEBHOOK (§15.1j)**: independent and complementary. Incoming webhooks need no Google Cloud project and are one-way; the Chat app needs a project, a Pub/Sub subscription and a service account, and is two-way. An agent can have both; they share no table, route or credential.
- **Known limitations (phase 1)**: no inbound attachments, no outbound file upload (Chat media upload needs user auth — file blocks are inlined as text when small), no processing indicator (reactions need user auth), no HTTP endpoint transport.
- **Flow**: `docs/memory/feature-flows/google-chat-integration.md`

### 15.1d Public Chat Session Memory (PUB-006)
- **Status**: ⏳ Not Started
- **Requirement ID**: PUB-006
- **Priority**: P2
- **Description**: Optional per-session persistent memory for public link users. When enabled, the agent accumulates structured knowledge about a user across the entire session lifetime — beyond simple message history replay — so it can recall facts, preferences, and context without re-reading every prior message.
- **Problem Statement**:
  - Currently, context is injected by concatenating the last N messages (max 10 turns) into the prompt. This breaks for long conversations (context window pressure) and loses facts from early in the session.
  - There is no mechanism for the agent to "remember" key facts it learned (e.g., user's name, goals, constraints) independent of raw message replay.
- **Key Features**:
  - **Opt-in per public link**: Toggle `memory_enabled` on `agent_public_links` (default: `false`). The public link creation/edit UI exposes this setting.
  - **Session metadata store**: Agent can write a structured JSON blob (`session_context`) to the session record after each turn — capturing facts, preferences, and a rolling summary of the conversation.
  - **Smart context injection**: When memory is enabled, the context prompt is built from (a) `session_context` (agent-written facts) + (b) recent messages (last 5 turns), instead of the current flat 10-turn replay. This keeps prompts shorter and more focused.
  - **Agent write-back endpoint**: `POST /api/public/session/{token}/memory` — accepts `session_context` JSON from the agent container after execution completes. The backend calls this automatically by passing the agent's response through a structured extraction step, OR the agent itself calls it via an injected tool.
  - **Session summary**: After every N turns (configurable, default 5), the backend triggers a lightweight summarization call to condense prior messages into `session_context`, freeing up context window space.
  - **No extra infra**: Uses existing `public_chat_sessions` table (add `session_context TEXT` column and `memory_enabled` on links table). No vector DB required in Phase 1.
- **Database Changes**:
  - `agent_public_links`: add `memory_enabled INTEGER DEFAULT 0`
  - `public_chat_sessions`: add `session_context TEXT` (JSON), `summarized_through_message_id TEXT`
- **API Endpoints**:
  - `PUT /api/agents/{name}/public-links/{id}` — extend to include `memory_enabled` toggle (reuse existing link update endpoint)
  - `POST /api/public/session/{token}/memory` — agent or backend writes updated `session_context`; requires valid `session_id` query param; no external auth (link token is sufficient)
  - `GET /api/public/history/{token}` — extend response to include `session_context` when memory is enabled
- **Context Prompt Format (memory enabled)**:
  ```
  ### Session Context (what I know about this user)
  {session_context JSON rendered as bullet list}

  ### Recent conversation (last 5 turns)
  User: ...
  Assistant: ...

  ### Current message
  User: {new_message}
  ```
- **Context Prompt Format (memory disabled)** — unchanged from current behavior (last 10 turns flat replay).
- **Summarization Trigger**: After every 5th user message, if `memory_enabled`, the backend schedules a background task that:
  1. Fetches all messages not yet covered by `summarized_through_message_id`
  2. Calls the agent with a special prompt asking it to extract structured facts and update `session_context`
  3. Saves the updated `session_context` and advances `summarized_through_message_id`
- **Frontend Changes**:
  - Public link settings panel: add "Session Memory" toggle with tooltip explaining behavior
  - No changes to `PublicChat.vue` — transparent to end users
- **Architecture Notes**:
  - Phase 1: Structured JSON blob in SQLite (no vector DB, no embeddings). Sufficient for most agent-user sessions.
  - Phase 2 (future): Embed messages and do semantic retrieval for very long sessions (>50 turns). Out of scope for PUB-006.
  - Memory is scoped to a single `public_chat_session` — there is no cross-session or cross-link memory.
  - Anonymous sessions have the same memory capability as email-verified sessions.

### 15.2 First-Time Setup
- **Status**: ✅ Implemented (2025-12-23; streamlined trinity-enterprise#49, 2026-06-23; scoped to unprovisioned installs #2381, 2026-08-24; marketplace claim trinity-enterprise#580, 2026-09-11)
- **Description**: Admin-account wizard for an install that has **no admin account yet** — a welcoming, animated single-screen first-run page (orbiting fleet constellation)
- **Key Features**: Bcrypt hashing, API key configuration in Settings. **Streamlined (#49)**: the log-copied **setup token was removed** (no token field); **admin email is required** (becomes the sign-in identity) with field order email → password (+confirm) → company → updates opt-in.
- **Audience (#2381)**: the wizard is scoped to installs that genuinely have no way in — blank `ADMIN_PASSWORD` dev, hand-rolled backends, a marketplace one-click image (below) — where login is blocked by the same `setup_completed` flag and the wizard is the only door. It does **not** render where `ADMIN_PASSWORD` provisioned an admin at boot (production compose requires the variable; `start.sh` refuses blank and auto-generates under `--unattended`; a marketplace image given a password in user-data), because there it can only overwrite a working account.
- **Marketplace claim (trinity-enterprise#580)**: a one-click marketplace image (DigitalOcean today) pre-provisions **no** admin. First boot leaves `ADMIN_PASSWORD` explicitly blank and records `ADMIN_PASSWORD_SOURCE=browser` in `.env`, so the first person to open the instance in a browser gets this wizard and creates the admin (email + password + product-updates consent) — no terminal, ever. The MOTD prints the URL to open, never a password. The operator-supplied path (cloud-init `write_files` → `/etc/trinity/admin-password`) is unchanged: admin pre-provisioned, wizard closed, MOTD says "the password you supplied". Two properties hold the browser-set password in place: a blank `ADMIN_PASSWORD` never re-syncs over it on reboot, and a `start.sh` re-run (the documented update path) neither refuses nor generates while `ADMIN_PASSWORD_SOURCE=browser` — a generated password would be written to `.env` and re-synced over the operator's own on the next boot. Every other install is unchanged: `ADMIN_PASSWORD_SOURCE` is set only by first boot. Nothing else becomes claimable: only `docker-compose.hosted.yml` renders a blank `ADMIN_PASSWORD` (prod keeps `:?`), and it forwards `ADMIN_PASSWORD_SOURCE=${…:-unset}`, so a hand-run hosted stack with a blank password and no marker gets 403 from this endpoint (checked after the existing-admin refusal, before hashing) telling the operator to set `ADMIN_PASSWORD` or run `start.sh --hosted`; an absent variable (dev compose) is unaffected. No one-time claim token: it could reach the operator only through the MOTD, which is a terminal. The window between instance creation and the first visit is an **accepted risk** (2026-09-10) — see `docs/DEPLOYMENT.md` → Security Recommendations. Regression: `tests/unit/test_ent580_marketplace_admin_claim.py`, `tests/unit/test_2281_firstboot_password.py`, journey J01's two variants.
- **Security (#2381)**: `POST /api/setup/admin-password` refuses whenever a usable admin account already exists — its own precondition, not the derived flag, which said `false` on every fresh install and made the endpoint an unauthenticated admin-takeover surface. Fail-closed on a DB read error; checked above the bcrypt hash on this unauthenticated, unrate-limited route. This closes ent#49's tokenless window **without reinstating the token**: ent#49 priced that tradeoff on "there is no admin yet", which now holds exactly where the wizard still renders. See `docs/DEPLOYMENT.md` → Security Recommendations for the residual (an unprovisioned install on a public IP).
- **Related**: the product-updates opt-in has no home outside this wizard and needs a Settings surface — `abilityai/trinity-enterprise#463`. The admin sign-in email is captured post-login instead (the `email` step of the ent#581 first-run overlay, `components/onboarding/FirstRunOverlay.vue` over `firstRunSteps.js`; formerly `AdminEmailNudge.vue`).
- **Flow**: `docs/memory/feature-flows/first-time-setup.md`

### 15.3 Per-Agent API Key Control
- **Status**: ✅ Implemented (2025-12-26)
- **Description**: Agents can use platform API key or user's own Claude subscription
- **Key Features**: Toggle in Terminal tab, container recreation on change

---

## 23. Nevermined Payment Integration (x402 Protocol)

> **Design**: Per-agent monetization via Nevermined x402 payment protocol.
> Spec: `docs/requirements/NEVERMINED_PAYMENT_INTEGRATION.md`
> Flow: `docs/memory/feature-flows/nevermined-payments.md`

### 23.1 Backend Foundation
- **Status**: ✅ Implemented (2026-03-04)
- **Requirement ID**: NVM-001
- **Description**: Database schema, encrypted credential storage, payment logging
- **Key Features**:
  - `nevermined_agent_config` table with AES-256-GCM encrypted NVM_API_KEY
  - `nevermined_payment_log` audit trail for verify/settle/reject actions
  - Migration #23 (idempotent)
  - `NeverminedOperations` DB module following subscription pattern

### 23.2 Payment Service
- **Status**: ✅ Implemented (2026-03-04)
- **Requirement ID**: NVM-001
- **Description**: Verify/settle lifecycle via payments-py SDK
- **Key Features**:
  - `NeverminedPaymentService` with lazy SDK imports (`NEVERMINED_AVAILABLE` flag)
  - `build_402_response()` using SDK's `build_payment_required()` helper
  - `verify_payment()` — 15s timeout, wrapped in `asyncio.to_thread()`
  - `settle_payment()` — 30s timeout, 3 retries with exponential backoff
  - Graceful degradation: 501 if SDK not installed
- **Plan scheme — card (fiat) plans must be payable (#3215)**: the SDK's
  `build_payment_required` defaults `scheme="nvm:erc4337"`, and the facilitator is
  POSTed the requirements document verbatim, so `accepts[0].scheme` is the **only**
  channel the scheme travels through. Passing no scheme made every fiat plan's
  token fail verification. `_build_payment_required` now takes a `PlanScheme`
  (`None` = the pre-#3215 document, which is what keeps crypto bytes identical per
  environment). Two sources, in order:
  - **the presented token** (`scheme_from_token`) for **verify and settle** — the
    token body carries `accepted.{scheme,network,planId}`, so the money path makes
    no network call and a settle re-driven hours after its verify is byte-stable
    with it. Caller-supplied, therefore allow-listed against the SDK's scheme and
    `SupportedNetworks` vocabularies and checked against this agent's plan id;
    anything else falls through to the plan-resolved scheme, then to the default.
  - **the plan** (`resolve_plan_scheme`) for the **402 and `/info`**: `plans.get_plan`
    parsed with the SDK's own keys (`registry.price.isCrypto`,
    `metadata.plan.fiatPaymentProvider`; parity-tested against the SDK's
    `resolve_scheme`/`resolve_network`), behind a `(environment, plan_id)` cache
    (positive 300 s, negative 30 s), per-key single-flight futures, its own 2-slot
    gate — **never** a facilitator slot, so an anonymous 402 flood cannot starve
    paying traffic — stale-while-revalidate, and a WARNING once per negative window
    (the SDK swallows the same failures at DEBUG, which is how a card plan silently
    stayed crypto). Knob: `NEVERMINED_PLAN_LOOKUP_TIMEOUT_SECONDS` (default 5.0),
    `NEVERMINED_PLAN_LOOKUP_MAX_INFLIGHT` (default 2).
- **Public origin for `resource.url` (#3215)**: `utils/public_url.py::public_base_url`
  is the single owner for both surfaces, with two precedences one keyword apart.
  **Each 402 is minted for the origin the caller actually used** (the paid door, the
  A2A door, `/info`): configured public origin (Settings `public_chat_url` →
  `PUBLIC_CHAT_URL` → `FRONTEND_URL`) **only when its host equals the request
  host**; otherwise the request host with an https **upgrade** (never a downgrade)
  read from the **raw** `X-Forwarded-Proto` header. **The agent card advertises the
  configured public origin** (`configured_wins=True`, unchanged from before #3215) —
  it is a discovery document republished to buyers elsewhere, and the
  `get_agent_a2a_card` MCP tool reads it from `backend:8000`; with nothing
  configured it falls back to the request host on the same upgrade-only rule. A
  buyer that follows the card arrives on the configured host, so the 402 it meets
  there is minted for that host. Raw, not `request.url.scheme`:
  the prod/hosted compose `command:` overrides the image CMD and drops
  `--proxy-headers --forwarded-allow-ips`, so uvicorn applies no forwarded headers
  there at all. The frontend nginx's `$fwd_proto` map stops it clobbering an
  upstream `https` with its own `$scheme`. Restoring the uvicorn flags is a trust
  change (it re-prices `request.client.host` for every per-IP limiter) and is
  deliberately out of scope.

### 23.3 Paid Chat Endpoint
- **Status**: ✅ Implemented (2026-03-04)
- **Requirement ID**: NVM-001
- **Description**: Public x402 endpoint for external callers
- **Endpoints**:
  - `POST /api/paid/{agent_name}/chat` — 402/403/200 flow; accepts `Idempotency-Key` (#1018)
  - `GET /api/paid/{agent_name}/info` — Public agent info + payment requirements. It
    is the card's `paymentInfoUrl`, from which a payment-aware client pays on its
    FIRST request, so it loads the config **with the key** (#3215) to resolve the
    plan's real scheme and emits an **absolute** `resource.url`. The key is used
    server-side only and never appears in the body.
- **Flow**: No header → 402; invalid token → 403; valid → verify → (idempotency gate) → execute → settle → receipt
- **Settlement-ordering / honest status (#1018)**: `verify_payment` does **not** burn credits —
  only `settle` does. When a settle fails after retries the endpoint keeps HTTP 200 + the delivered
  `response` (deliver-then-reconcile) but the top-level `status` is **`"success_unsettled"`** (NOT the
  old lying `"success"`), with `payment:{settled:false, settle_retry_needed:true, error}`. A concurrent
  settle held by the #1084 effect guard returns `status:"success_unsettled"` +
  `payment:{settled:false, settle_in_progress:true}` — the concurrently-running settle (holding the same
  local `agent_request_id` guard claim) completes it once; the guard, not a provider token, is what
  prevents a double-burn (`agent_request_id` is a Nevermined observability id, not an exactly-once token —
  residual at-least-once retry tracked by #1408). A `failed` execution no longer echoes the response body
  (a `cancelled` turn still does, #679).
- **Idempotency (Invariant #18, #1018)**: the boundary accepts an optional `Idempotency-Key` header
  but always keys on `sha256(payment-signature ∥ message)` (the native client-retry unit) — a client
  re-POST replays the completed work and re-attempts settle rather than re-running the LLM (double cost).
  In-flight duplicate → 409; a completed **settled** snapshot replays verbatim (`X-Idempotent-Replay: true`);
  a completed **unsettled** snapshot re-drives `settle_payment_once` (deduped only against a *concurrent*
  same-id settle via the `payment:{agent_request_id}` guard — not provider-idempotent; #1408) and
  converges the stored snapshot to settled. A divergent
  client header never forks execution; an underivable key (missing token/body) disables dedup (fail-open,
  never a constant collision).

### Cross-Execution Idempotency Key on Human-Facing Sends (trinity-enterprise#665)
- **Status**: ✅ Implemented
- **Description**: `send_message`, `call_user` and `send_group_message` accept an optional caller-declared `idempotency_key` + `idempotency_ttl` (60–86400 s, default 86400). Two sends with the same `(agent, target, key)` inside the TTL, from any executions, deliver once; the store decides races (one winner; a concurrent claimer gets a retryable 409).
- **Result**: keyed sends return `sent`; a suppressed send returns `success:true, sent:false, suppressed_by:"idempotency_key", first_sent_at, first_execution_id`. Keyless requests and responses are unchanged.
- **Never content-derived** (the #1422 failure): the key is the caller's string; the message text is not part of it.
- **Visibility**: audit event (`suppressed` / `group_message_suppressed` / `voip_call_suppressed`) plus a `Trinity`-labelled `system` row in the first send's conversation session (DM + group; calls audit only).
- **Order**: consent → key → rate limit → deliver. Composes with the per-turn `effect_guard` (#1084); flow: `feature-flows/effect-idempotency.md`.

### Proactive Messages into the Workspace, with Named Refusals (trinity-enterprise#1221)
- **Status**: ✅ Implemented (2026-11-11)
- **Description**: `send_message(channel="web")` delivers into the person's **Workspace** conversation with the agent (their Main thread) instead of always refusing, and `auto` (`telegram → slack → web`) lands there when the person has no other channel. A person who works only in the Workspace is reachable.
- **Key Features**:
  - Recipient bounded as before (consent — `allow_proactive` or ownership — rate limit, effect guard) plus the scheduled-Workspace-delivery gate (block list fail-closed, roster incl. owned)
  - `web` only from the agent's own key (`web_agent_only` otherwise), never from inside the recipient's own Main turn (`workspace_in_turn`)
  - One row, `source="proactive"`, deterministic id (a retry after a post-commit failure writes nothing new); the agent's next turn reads it as a between-turns message; the Workspace UI never shows it as a turn's answer
  - Honest status: a web success reports `delivery: "workspace_inbox"` — delivered, but nothing notifies the person
  - Every refusal is named: a per-channel reason code, and a `channels` map on the 404 for role- and email-addressed sends (codes only, never an address); the MCP tool returns them instead of a hardcoded sentence
  - The Execution Context stops calling an unreachable primary "permitted" (§12.6.2 `proactive_reachable`)
- **Out of scope**: proactive voice into the Workspace; any push/email nudge for unread Workspace messages
- **Flow**: `docs/memory/feature-flows/proactive-messaging.md`

### Configurable Proactive Message Rate Limits (#1609)
- **Status**: ✅ Implemented (2026-07-14)
- **GitHub Issue**: #1609
- **Description**: The anti-spam caps on **agent-initiated** ("proactive") channel sends — introduced hardcoded by #349/#350/#321 — are admin-configurable. **Inbound replies (DM/@mention/thread via the channel adapters) are NEVER subject to these caps**; only agent-initiated sends are.
- **Five caps** (per hour, shipped defaults reproduce prior behavior exactly): Slack per-channel (10) / per-agent (100); Telegram per-group (10) / per-agent (100); proactive-DM per-recipient (10).
- **Config**: `settings_service.get_proactive_rate_limit(key)` — runtime-resolved from `system_settings` (no cache, `--workers 2`-consistent, no migration; #506 shape), fail-open to the shipped default. `0 = unlimited` (disables that cap; the PUT warns). Read at request time by `routers/slack.py`, `routers/telegram.py`, and `services/proactive_message_service.py`.
- **Endpoints**: `GET/PUT /api/settings/proactive-rate-limits` (admin; registered before the `/{key}` catch-all, which rejects these keys; range-validated `[0, 1000000]` with a named 422; audit-logged). Surfaced in Settings → General ("Proactive message limits" card).
- **Limiter unification**: Telegram's bespoke per-process in-memory bucket migrated to the shared Redis sliding-window limiter (`services/rate_limiter.py`, #1023) — matching Slack and fixing multi-worker inconsistency. 429 messages name which cap fired.

### 23.4 Admin Configuration
- **Status**: ✅ Implemented (2026-03-04)
- **Requirement ID**: NVM-001
- **Description**: Authenticated CRUD for Nevermined config
- **Endpoints**:
  - `POST/GET/DELETE /api/nevermined/agents/{name}/config`
  - `PUT /api/nevermined/agents/{name}/config/toggle`
  - `GET /api/nevermined/agents/{name}/payments`
  - `GET /api/nevermined/settlement-failures` (admin)
  - `POST /api/nevermined/retry-settlement/{log_id}` (admin) — honest **501** (#1018): server-side
    retry is unsupported because the payer access token is not stored (it is a whole-plan-budget bearer
    credential). Previously a misleading 200 "queued" stub that did nothing. The workable path is
    client-driven — re-present the same `payment-signature` to `/api/paid/{agent}/chat` (replays +
    re-settles deterministically). Durable stored-credential server-side retry is a Tier 2 follow-up.

### 23.5 Frontend UI
- **Status**: ✅ Implemented (2026-03-04)
- **Description**: Payments tab in Agent Detail page
- **Component**: `NeverminedPanel.vue`
- **Features**: Config form, enable/disable toggle, paid endpoint URL display, payment log table

### 23.6 MCP Tools
- **Status**: ✅ Implemented (2026-03-04)
- **Description**: 4 MCP tools for Nevermined management
- **Tools**: `configure_nevermined`, `get_nevermined_config`, `toggle_nevermined`, `get_nevermined_payments`

### 23.7 The same paywall on the A2A door (ent#679) — pointer
- **Status**: 🚧 In Progress
- **Home**: `docs/memory/requirements/mcp.md` **§32.6**. The A2A inbound door
  (§32.2 there) owns the gate, so the requirement lives with the door and this
  is a pointer, not a second description.
- **What changes here**: §23.3's settle / replay / `success_unsettled` logic is
  no longer paid-door-only — both doors call one orchestrator
  (`services/paid_turn_service.py`), so the #1018 branches have one home. The
  paid door's own behaviour is unchanged. `credits_per_request` now accepts
  **0** for a Nevermined *duration* plan (charged by time, not per call); a
  negative is still a named 422 (§32.6 FR-11).

### 23.8 Card delegation binding (ent#965/#966)
- **Status**: 🚧 In Progress
- **Requirement ID**: NVM-DELEG-001
- **Description**: The **buyer** side of Nevermined, beside the provider-side
  paywall above. A person funds one agent with a card **mandate held by
  Nevermined**: Nevermined stores the card, holds the mandate and settles every
  purchase. Trinity stores only the delegation id it was handed, injects it into
  the agent, reads the remaining budget back **live from Nevermined** and
  revokes the mandate **at Nevermined** on request. No string, response or
  document may say Trinity holds a card or settles money (ent#932).
- **FR-1 Organization (admin)** — one Nevermined organization per instance
  (singleton `nevermined_organization` row): `org_id`, `environment`
  (`sandbox` | `live`), and two **write-only** secrets (widget secret, agent
  API key) in one AES-256-GCM envelope (Invariant #12).
  `GET/PUT/DELETE /api/nevermined/organization`, `require_admin`.
  GET is always 200 with `configured: true|false` and never returns a secret.
  PUT: first create needs both secrets (422 `secret_required`); an absent
  secret on update keeps the stored one; a key carrying a `sandbox:`/`live:`
  prefix that contradicts `environment` → 422 `environment_mismatch`; changing
  `environment` or rotating the agent API key while any live agent holds an
  active binding → 409 `delegations_active`. DELETE with active bindings →
  409 `delegations_active`. Every write leaves a `configuration` audit row
  naming which secrets changed, never their values.
- **FR-2 Widget session** — `POST /api/nevermined/agents/{agent_name}/widget-session`
  (`require_person` + owner tier, uniform 404). Mints a Nevermined widget
  session for the **signed-in person's email** server-to-server and returns it
  with `Cache-Control: no-store`. Its own concurrency gate, never the
  paid-chat verify/settle gate. Errors: 409 `nevermined_not_configured`, 422
  `email_required`, 503 `nevermined_busy` (+`Retry-After`), 503
  `nevermined_unreachable`, 502 `nevermined_rejected` (upstream status only,
  never the upstream body), 429 rate limit.
- **FR-3 Binding** — `POST/GET/DELETE /api/nevermined/agents/{agent_name}/delegation`.
  One active binding per agent, enforced by a partial unique index. A **second
  bind while one is active is refused** (409 `delegation_active` — revoke the
  current mandate first), so an explicit revoke is the only way a mandate
  ends. Bind on a stopped agent → 409 `agent_not_running`. Rows are kept on
  agent delete (stamped `agent_deleted_at`) as a financial record and never
  block the organization or a later agent of the same name. Trinity never
  overwrites or removes an `NVM_API_KEY` it did not write: a bind that finds
  one in the agent's `.env` that is not the organization's agent key (any
  line, parsed as the agent's reader parses it) is refused with 409
  `agent_key_present` and writes nothing; the organization's own key left
  behind by a revoke with the agent down passes, so `api_key_injected` is
  always true on a real bind (the column stays as the record of older rows,
  and revoke removes `NVM_API_KEY` only when it is set). After a key
  rotation a stale organization key is refused the same way until removed.
  If the agent is down at revoke, the delegation id left in `.env` is inert
  but the organization's agent key stays live until the next bind rewrites
  it or a person removes it — the `env_note` says so.
  - **POST** (`require_person` + owner tier, 201): order is org configured
    (409 `nevermined_not_configured`) → rate limit → active row (409
    `delegation_active`, nothing upstream, no env read/write) → agent running
    (409 `agent_not_running`) → ONE Nevermined verify (404 → 422
    `delegation_not_found`; a present non-active status → 422
    `delegation_inactive`; an absent status binds) → `.env` read (a file the
    agent did not hand back as text — non-UTF-8, a read error, or an image too
    old to report it absent — is 409 `env_unreadable`, no row and no write,
    never read as empty: trinity-enterprise#1073) → a
    hand-set `NVM_API_KEY` (409 `agent_key_present`, no row, no write) → row insert
    (a concurrent bind tripping the partial unique index → 409
    `bind_in_progress`) → inject `NVM_DELEGATION_ID`/`NVM_API_KEY`/`NVM_ENVIRONMENT`
    (failure deletes only the inserted row → 503 `agent_unreachable`). Response
    is the GET shape plus `effective: "next_execution"` and `api_key_injected`.
  - **GET** (read tier, uniform 404; an agent key reads only itself — a
    sibling is the same 404): always 200 with `agent_name`, `configured`,
    `funded`, `delegation`, `live`, `history` — `agent_name` is present in
    every shape, including not-configured and unbound. `live` numbers are
    copied from Nevermined, `null` when absent (never derived); Nevermined
    unreachable/busy → `source: "unavailable"`, `status: "unknown"`.
  - **DELETE** (`require_person` + owner tier): 404 `no_active_delegation`;
    revokes at Nevermined first (2xx/404 = revoked; else 503/502, nothing local
    changes), then the row, then best-effort env removal — agent down → 200
    with `env_removed: false` and an `env_note`; a `.env` not readable as text
    → 200, `env_removed: false`, the file left exactly as it is and an
    `env_note` starting `env_unreadable` (trinity-enterprise#1073).
  - **MCP**: `get_agent_spending` (GET pass-through) and
    `revoke_agent_delegation` (DELETE; advertised to `user` keys only, the one
    key scope `require_person` admits — trinity-enterprise#719).
- **FR-4 Errors** are `{"detail": {"code", "message"}}` so the panel (ent#967)
  branches on `code`. Secrets, the session token, the agent's `.env` and any
  upstream body never appear in a response or a log line.
- **FR-5 Panel (ent#967)** — `components/NeverminedSpendingPanel.vue`, mounted
  on the agent's Payments tab directly below `NeverminedPanel` (one block, so
  it moves with ent#889). Pure rules live in `utils/neverminedSpending.js`.
  - **States**, derived from the FR-3 GET only (the panel never calls the
    admin organization route): loading (skeleton, never the empty copy) →
    failed (`LoadFailed` + Retry) → `configured:false` (admins get a link to
    Settings › Integrations, others are told an admin sets it up) →
    `funded:false` (an **Enroll a card** action for the owner tier while the
    agent is running; disabled with a "start the agent first" hint when it is
    stopped; text only for a shared viewer) → `funded:true` (remaining, limit,
    spent, purchases and expiry copied from `live`, a **Revoke** action for
    the owner tier, "takes effect at the agent's next run"). `live.source:
    "unavailable"` or `status: "unknown"` renders every number as unknown —
    never a locally derived figure such as `limit − spent`. No replace
    affordance: a funded agent offers Revoke only (FR-3).
  - **Freshness**: no polling — one read on mount/activate, after a verb, and
    on Refresh. A failed refresh keeps the last data on screen with a stale
    banner. A response for another agent or a superseded request is dropped.
  - **Enroll** uses the Nevermined widget SDK's combined `setupCard` flow
    (pinned version, loaded on demand): inline where the slot is at least
    440 px wide, the SDK's fullscreen overlay otherwise; the returned ids are
    bound through FR-3 POST and kept in this browser until bound, so a failed
    bind is retried without a second widget round. A frame the browser blocks
    offers Nevermined's hosted redirect page as a fallback.
  - **Revoke** goes through FR-3 DELETE behind a `ConfirmDialog` that restates
    the consequence, so the row, the audit trail and the agent's `.env` move
    together.
  - **Copy**: every text surface names Nevermined as the holder of the card
    and the mandate and carries the literal "Nevermined holds the card"; none
    reads as Trinity holding a card or settling money (ent#932). The
    backend's `message` is the default error copy; `code` (or the HTTP status
    when there is none) selects only the recovery action.
  - The admin organization form (FR-1) is
    `components/settings/NeverminedOrganizationPanel.vue` on Settings ›
    Integrations, not on the agent tab.

---

## 27. Mobile Admin PWA (MOB-001)

Standalone mobile-friendly admin page for managing agents on the go. Designed as a Progressive Web App (PWA) installable from URL — completely separate from the main UI with no navigation links to it.

### 27.1 Mobile Admin Page
- **Status**: ✅ Implemented (2026-03-14)
- **Requirement ID**: MOB-001
- **Description**: Standalone Vue page at `/m` route, admin-only, not linked from main UI navigation. Self-contained login + management interface optimized for mobile devices.
- **Key Features**:
  - Admin password login (inline, no redirect to main login page)
  - Bottom tab navigation (mobile UX pattern): Agents, Ops, System
  - Dark theme by default (OLED-friendly)
  - Touch-optimized: 16px min font, large tap targets, no hover-dependent interactions
  - iOS safe area support (`viewport-fit=cover`, notch handling)
  - Pull-to-refresh on all tabs
  - Auto-polling with configurable intervals

### 27.2 Agents Tab
- **Status**: ⏳ Not Started
- **Requirement ID**: MOB-001-AGENTS
- **Description**: Simplified agent list with essential management actions
- **Key Features**:
  - Agent cards showing: name, status (running/stopped), type badge
  - Start/stop toggle per agent (inline)
  - Tap agent to expand: logs tail, CPU/memory stats, last activity
  - Search/filter by name
  - System agents hidden by default

### 27.3 Ops Tab
- **Status**: ✅ Implemented — queue + alerts (answer payload + explicit-submit parity: #2370, 2026-08-21); the "cost alerts summary" bullet below is not built
- **Requirement ID**: MOB-001-OPS
- **Description**: Mobile-optimized Operating Room showing items needing attention
- **Key Features**:
  - Needs Response queue with expandable cards
  - Respond/acknowledge actions inline, by item type (desktop parity, #2370): approval = select an option → restated consequence → optional note → explicit `Send: <option>` (never a one-tap irreversible answer), or the **Something else** chip (#3242; hidden on a gate approval) → required instruction → `Send instruction`; question = text answer; alert = `Got it`. The payload is the desktop's — the decision in `response` (an option, or the reserved `(something else)`), a note or the instruction in `response_text` — built by the shared `utils/operatorQueue.js`, so a Deny can no longer be recorded as an approval
  - Notification list with priority badges
  - Badge count on tab icon
  - Cost alerts summary

### 27.4 System Tab
- **Status**: ⏳ Not Started
- **Requirement ID**: MOB-001-SYSTEM
- **Description**: Fleet-level operations and health overview
- **Key Features**:
  - Fleet health summary (running/stopped/error counts)
  - Emergency stop button (with confirmation)
  - Fleet restart action
  - Schedule pause/resume all
  - Cost overview from `/api/ops/costs`

### 27.5 PWA Configuration
- **Status**: ⏳ Not Started
- **Requirement ID**: MOB-001-PWA
- **Description**: Progressive Web App manifest and service worker for "Add to Home Screen" installation
- **Key Features**:
  - Web App Manifest (`mobile-manifest.json`): standalone display, portrait orientation, Trinity branding
  - Service Worker: network-first with cache fallback for static assets, skip API caching
  - iOS PWA meta tags: `apple-mobile-web-app-capable`, status bar style, touch icons
  - Start URL: `/m` (auto-loads mobile admin)
  - Shortcuts: Agents tab, Ops tab
- **Reference**: DGX Sparky PWA implementation (internal DGX project, not in this repo) for patterns

### 27.6 Mobile CSS Optimizations
- **Status**: ⏳ Not Started
- **Requirement ID**: MOB-001-CSS
- **Description**: Mobile-specific CSS for native-feeling interactions
- **Key Features**:
  - `touch-action: manipulation` (remove 300ms tap delay)
  - `-webkit-tap-highlight-color: transparent`
  - 16px minimum input font size (prevents iOS auto-zoom)
  - iOS keyboard handling via `visualViewport` API
  - CSS safe area insets for notched devices
  - Prevent overscroll bounce on iOS

---

## 46. External Client Roster (Access/Sharing redesign — epic #16)

### 46.0 Channels is a pane in Settings (trinity-enterprise#340)

Everything an owner sets about outsiders reaching an agent lives in **Settings › Channels**, by the operator's re-scope of 2026-10-13 under trinity#966. There is no Sharing or Channels tab: `?tab=sharing` and `?tab=channels` land on `?tab=settings&section=channels`, and `&channel=slack|telegram|whatsapp|voip` also opens that channel's dialog.

- **Header**: one line with the policy, how many are waiting, and where the agent is reachable.
- **Who can chat**: Restricted or Open, and pending requests behind Review.
- **Messaging**: one row per channel, with config in a dialog. The dedicated Slack bot is a tab in the Slack dialog.
- **Web**: public links and Portal clients. Shared files stay in Settings › Storage.
- **How it speaks outside**: public chat model and additional instructions, each edited in a dialog, and voice replies.
- **Who has talked to it**: a summary row, with the full client roster behind it.
- The MCP connector is in **Settings › Integrations**.
- **Honest states**: a value that failed to load says so and offers a retry. It never reads "Not connected", zero people or "Not set", and an editor can't open over a value that failed to load, since saving it would overwrite what's stored.

### 46.1 Surface External Channel Clients on the Channels pane (#20)

**Description**: The Settings › Channels answers "who is actually talking to this agent
through a channel?" with a read-only **client roster** — external users (no
Trinity account) who have messaged the agent via a channel. Activity is already
collected per channel link (`verified_email`, `message_count`, `last_active`)
but was never surfaced. This is the read surface; the per-client controls on it
are §46.2 (#21).

- **FR-1 — Aggregated roster endpoint**: `GET /api/agents/{name}/clients`
  (owner/admin via `OwnedAgentByName`) returns one entry per external client
  across channels: `channel`, `identity` (channel-native handle/phone),
  `display_name`, `verified_email`, `message_count`, `last_active`. Sorted by
  `last_active` descending (never-active rows last).
- **FR-2 — Channel coverage**: roster v1 covers **Telegram**
  (`telegram_bindings` → `telegram_chat_links`) and **WhatsApp**
  (`whatsapp_bindings` → `whatsapp_chat_links`) — the channels that record the
  full `(verified_email, message_count, last_active)` triple per user. Slack
  (verifications carry email but no activity counters) and VoIP (call logs) are
  additive follow-ups; the response model is channel-extensible so they slot in
  without a contract change.
- **FR-3 — DB-sourced**: no write actions in this slice (§46.2 adds them). The roster renders even
  when the agent container is stopped (DB-sourced). Empty roster renders an
  explicit empty state, not an error.
- **FR-4 — Tenant boundary**: the endpoint is scoped to the path agent; the DB
  join filters by `agent_name` through the channel binding, so a client of
  another agent never appears.

### 46.2 Per-Client Access Controls — Block / Revoke / Approve (trinity-enterprise#21)

**Description**: The owner acts on one external client from the roster, not only
through the agent-wide access policy. OSS-core, like the portal-client controls
(ent#281) and the roster itself.

- **FR-1 — Access state on the roster**: each entry also carries `client_id`
  (the channel-native sender id the controls key on: Telegram user id, WhatsApp
  `whatsapp:+…` phone) and `access` — `blocked` (with `blocked_at`,
  `blocked_by_email`, `block_reason`), `granted` (their verified email is shared
  on this agent), `pending` (with the `access_request_id` approve needs), or
  `none` (the policy decides). A block outranks the other states.
- **FR-2 — Block / unblock**: `POST /api/agents/{name}/clients/block`
  (`{channel, client_id, reason?}`) and `…/clients/unblock`. Per agent and per
  channel, keyed on the sender id, so a client who never verified an email is
  blockable. Idempotent (the first block's time, actor and reason are kept).
  A block keeps the client's share and history; unblocking restores exactly what
  they had. Unblocking an unblocked client is 409.
- **FR-3 — Enforcement**: the channel router drops a blocked sender's message
  right after resolving the agent — before rate limiting, typing indicators,
  the access policy, auth prompts or access requests — with **no reply**, in DMs
  and groups alike, whatever the policy (open access included). The same holds
  on every other way in: an observed group message is not recorded, a transport
  command (`/login`, `/reset@bot`) is dropped before it is answered, and the
  agent cannot send them a proactive message on that channel.
- **FR-3a — Reachable on the roster**: a blocked client whose chat links are gone
  (a bot unbind) and a client held at the gate who filed an access request (by
  its `requester_channel_id`, §46.3) are listed too, so a block can always be
  lifted and a held client can be blocked or approved.
- **FR-4 — Revoke**: `POST /api/agents/{name}/clients/revoke` removes the
  client's share on this agent (409 when there is none). Under a restricted
  policy their next message files a fresh access request; under open access the
  policy still admits them, so block is the control that always holds. A
  blocked client can be revoked too.
- **FR-5 — Approve**: the row's `access_request_id` drives the existing
  `POST /api/agents/{name}/access-requests/{id}/decide`; no new route.
- **FR-6 — Authority and audit**: owner or admin of the agent
  (`OwnedAgentByName`) and a person (`require_person`, ent#719) — the unshare
  gate, since revoke is an unshare and the effect is this agent only. Each
  control writes an `authorization` audit row (`channel_client_block` /
  `_unblock` / `_revoke`) naming channel and client. A control on a client that
  never reached this agent is 404.
- **FR-7 — Lifecycle**: `channel_client_blocks` is registered in the agent
  cleanup registry (CASCADE): re-keyed on rename, removed on delete.

### 46.3 An Access Request Names Who Asked (trinity-enterprise#737)

**Description**: The owner approves a person, not a bare email. A channel access
request records who asked, as the channel saw them, and the owner's pending list
shows that person, plus where the same channel identity has been seen before.

- **FR-1 — Capture**: `access_requests` gains `requester_channel_id` (the
  channel's stable user id: Telegram id, Slack member id, WhatsApp number),
  `requester_handle`, `requester_name`, `requester_chat_id` and
  `requester_thread_id`. All nullable, and filled only from what the channel
  exposes (`ChannelAdapter.requester_identity`):
  - **Telegram:** id, @username and first/last name.
  - **WhatsApp:** number and profile name.
  - **Slack:** member id, handle, display name, channel and thread.

  Nothing is guessed. Values are trimmed and bounded at 256 characters.
- **FR-2 — Every path**: the per-message router gate and the Telegram and
  WhatsApp `/login` flows pass the identity. Extraction is best-effort: a
  failure records the request without identity rather than losing it. The
  public link has no channel identity and records none.
- **FR-3 — One request, one identity**: a refreshed request replaces the whole
  identity, so a request from a channel that exposes less never inherits
  another's. A decision keeps the identity on the decided row.
- **FR-4 — The owner's view**: `GET /api/agents/{name}/access-requests` returns
  the identity fields, `identity_captured` (False for the public link and for
  rows older than this change), and `known_as`. `known_as` lists the same
  channel identity seen before: an earlier request (approved / denied / asked)
  or an email it verified on a Telegram/WhatsApp bot. It is limited to agents
  the viewer may manage (`can_user_share_agent`: owner or admin), excludes the
  request itself, and is capped at 10.
- **FR-5 — UI**: the Settings › Channels's pending list leads with the name (or
  @handle, or the email), then the handle, the channel and its id, then the
  email. Up to three "seen before" chips are shown, with a counted rest. A
  public-link request reads "Email only — public link", and an older one reads
  "Identity not captured".
- **FR-6 — Personal data**: the list is owner/admin only, as before. The rows
  are removed with the agent (`access_requests` is CASCADE in
  `db/agent_cleanup.py`). Not done: the agent data export (#1169) carries the
  container's `data/` only, with no platform records of any kind, so there is
  no export these rows could join without a new export format.

---

## 47. Public & Channel Custom Instructions (#1205)

### 47.1 Per-Agent Public-Facing System-Prompt Fragment (#1205)

**Description**: An agent owner can attach extra system-prompt instructions that
apply **only to public-facing conversations** — public links, channel chats
(Slack/Telegram/WhatsApp), and x402 paid chat — without changing the agent's
behavior in their own authenticated chats, scheduled runs, loops, or
agent-to-agent calls. The text-surface counterpart of `voice_system_prompt`.
Edited in **Settings › Channels**.

- **FR-1 — Storage**: `agent_ownership.public_channel_system_prompt TEXT`
  (versioned migration, Invariant #3). Unset/empty is the default.
- **FR-2 — API**: owner-only `GET/PUT /api/agents/{name}/public-prompt`
  mirroring the voice-prompt endpoints; PUT enforces a 4000-char cap;
  empty/whitespace clears the value.
- **FR-3 — Injection surfaces**: when set, the fragment is folded into the
  `caller_prompt` passed to `compose_system_prompt` at exactly three sites —
  `adapters/message_router.py` (all channels), `routers/public.py` (public chat
  sync + async), and `routers/paid.py` (x402). It composes with the MEM-001
  per-user memory block (public fragment first, then memory).
- **FR-4 — Scope exclusion**: NOT applied to authenticated web Chat/Session
  tabs, scheduled executions, loops, or agent-to-agent calls — those paths never
  call the folding helper.
- **FR-5 — Strict no-op**: an unset value changes nothing for existing agents;
  a DB lookup failure degrades to the memory block alone (never blocks a chat).
- **FR-6 — Group chats**: applied to group channels too (group surfaces are
  public-facing).

### 47.2 Selectable Model Catalog — Single Source of Truth (#2086)

**Description**: The selectable Claude-model catalog was hand-maintained in three
independent places (the #894 backend allow-list, the `ModelSelector.vue` picker,
and the `Settings.vue` admin fleet-default dropdown) with no shared registry, so
the copies drifted silently — worst asymmetrically, since the allow-list is a
*validation* set (a shipping model missing there is rejected **422** on `PUT
.../public-channel-model`, unselectable even via the API, while the frontend lists
degrade quietly). #2086 centralizes it.

- **FR-1 — Single source**: `src/backend/services/model_catalog.py` defines
  `MODEL_CATALOG` (ordered `ModelEntry` list: `id`, `label`, `note`, and the
  policy flags). It is a **stdlib-only leaf** (imports nothing from
  `settings_service`/`database`) so codegen and the parity test load it DB-free.
- **FR-2 — Policy dimensions + a display marker**:
  - `public_channel` — selectable as the #894 per-agent public-channel override
    (`settings_service.PUBLIC_CHANNEL_MODELS` **re-exports** the derived set).
  - `admin_default_selectable` — offered in the admin fleet-default dropdown.
    Enforces the **#1080** posture: Haiku is public-channel-selectable but NOT
    admin-default (an admin must not be able to default the whole fleet to the
    cheap tier); the two legacy ids are picker-only (neither flag).
  - `recommended` — drives the admin dropdown's "(recommended)" marker; exactly
    one entry, **pinned to `PLATFORM_DEFAULT_MODEL_VALUE`** (#831, out of scope to
    change) rather than the loaded value.
  - `workspace` + `workspace_tier` (ent#403) — offered in the **Workspace
    composer's** client-facing dropdown, with the plain-language primary text the
    option renders (`"Most capable"`, `"Balanced — fast and smart"`, `"Fastest"`).
    A separate dimension rather than a reuse of `note`, which is copy written for
    the operator picker: joining `label — note` yields two options both leading
    with "Most capable" and one em-dash nested inside another. The derived set
    `WORKSPACE_MODELS` is the Workspace turn route's closed allowlist.
    **Subset rule, asserted at import: `WORKSPACE_MODELS ⊆ PUBLIC_CHANNEL_MODELS`**
    — the Workspace must never accept a model the #894 operator route would 422,
    or the two sources genuinely disagree. A second assertion refuses a workspace
    entry with no tier (the option would render blank). Both fields are appended
    **last** to the frozen dataclass and set by keyword: every entry passes its
    booleans positionally, so a field inserted anywhere else silently reassigns
    `public_channel` / `admin_default_selectable` / `recommended` with no error.
- **FR-3 — Generated frontend mirror**: `scripts/gen_model_catalog.py` emits the
  checked-in, do-not-edit `src/frontend/src/constants/modelCatalog.js` (Vite-bundled,
  CSP-clean `'self'` asset). `ModelSelector.vue` derives its picker and `Settings.vue`
  its admin dropdown from it. **No consumer keeps its own literal model list.**
- **FR-4 — CI guard**: `tests/unit/test_2086_model_catalog_parity.py` (rides
  `backend-unit-test.yml`, no `paths:` filter → every PR) **byte-matches** the
  committed JS against `render_js()` AND **structurally validates** the parsed
  records against the Python source (a wrong-but-fresh emitter fails too).
- **FR-5 — Preserved behavior**: `db.get_public_channel_model` still degrades an
  allow-list-absent stored value to the platform default (#1080); `ModelSelector.vue`
  still accepts free-text ids (incl. the `[1m]` extended-context suffix).
- **FR-6 — Adding a model is a single-file edit** (the human control the guard
  can NOT provide): the guard catches consumer-vs-source drift, not
  source-vs-reality staleness (Anthropic ships a model, nobody edits the catalog →
  all lists stay green but the model is unselectable). **When Anthropic ships a
  selectable Claude model, add one `ModelEntry` to `MODEL_CATALOG` and re-run
  `python scripts/gen_model_catalog.py`.** This is the docs/PR-checklist step the
  AC requires ("docs say where the file is").
- **FR-7 — Known-deferred display drift**: `services/ops_costs_service.py::_format_model_name`
  (formerly in `routers/ops.py`) is a display prettifier with no model list (a new
  id renders via its title-case fallback). It is the same drift class but is
  **deliberately out of scope** for #2086 — tracked as a follow-up, not silently
  folded into the centralized catalog. Its former frontend twin,
  `stores/observability.js::formatModelName`, was removed with the store in #3434.

### 48.1 Voice Replies v2 — Voice as a Per-Message Capability (trinity-enterprise#117)

**Description**: Reworks outbound voice replies (ElevenLabs TTS) so that voice is
a **capability the agent chooses per message**, not a hard rule that converts
every reply to speech. Enabling voice grants the agent the *ability* to speak;
each channel reply is delivered as **text by default** and becomes a voice note
only when the agent explicitly asks for it via a new `send_voice_reply` MCP tool.
Config moves to the agent's Settings surface (channel panels keep only a
per-channel on/off flag), and the ElevenLabs API key + a platform default voice
ID become runtime-configurable in platform Settings. OSS-core (the TTS layer,
adapters, and settings pattern are all OSS). Supersedes the always-voice behavior
of the epic #24 voice-replies feature.

- **FR-1 — Per-message choice (`send_voice_reply` MCP tool)**: an agent calls
  `send_voice_reply(text, execution_id, dedup_label?)` during a channel turn; the
  backend resolves the channel destination from the execution, synthesizes, and
  delivers the voice note immediately. The agent's normal final text reply is
  still delivered as text (the agent uses the existing `[NO_REPLY]` marker to
  suppress it for voice-only). Adapters no longer speak replies unconditionally —
  text is the default path.
- **FR-2 — Effect idempotency**: the send is wrapped in
  `idempotency_service.effect_guard("voice_reply", {recipient, channel}, …)`
  (#1084) so a re-delivered turn does not double-speak; an in-flight duplicate
  raises `EffectInProgressError` → 409.
- **FR-3 — Execution destination persistence**: `schedule_executions` gains
  `source_channel` / `source_channel_chat_id` / `source_channel_thread` (nullable,
  dual-track migration per #1183), populated by `message_router` on channel
  executions, so the tool can reconstruct the exact delivery target (works for
  groups and unverified users; no lossy email→chat-link guessing, no thread loss).
- **FR-4 — Agent-level config, channel-level flag**: voice enable + voice
  selection live once on the agent Settings surface (moved out of the three
  channel panels). Each channel panel keeps only a per-channel voice on/off flag:
  `agent_ownership.tts_voice_{telegram,slack,whatsapp}_enabled` (`INTEGER DEFAULT 1`
  so already-enabled agents keep the capability on every channel; dual-track
  migration). Effective voice = agent-enabled AND channel flag AND platform TTS
  available.
- **FR-5 — Capability advertisement**: the `send_voice_reply` tool is documented
  in the platform system prompt only when the agent has voice enabled AND the
  current channel's flag is on, so agents don't attempt voice where it can't
  deliver.
- **FR-6 — Fallback preserved**: any synthesis/delivery miss (no key, no voice id,
  channel flag off, over `TTS_MAX_CHARS`, provider/transcode error) returns
  not-delivered so the agent falls back to text — never a dropped reply.
- **FR-7 — ElevenLabs key + default voice in platform Settings**: admin
  `GET/PUT /api/settings/elevenlabs` sets/clears the key at runtime (no restart),
  stored AES-256-GCM encrypted (Invariant #12), surfaced as `configured: bool`
  only. Resolution precedence: stored setting → `ELEVENLABS_API_KEY` env → unavailable,
  read through an uncached runtime resolver (`--workers 2` safe). A platform
  default voice ID lives in the same panel; the agent-level voice falls back to it
  when the agent has no `tts_voice_id`. Changes audit-logged (key masked; default
  voice old→new). `GET /api/settings/feature-flags` exposes `tts_available`.
- **FR-8 — Migration of existing agents**: an already-`tts_voice_replies_enabled`
  agent keeps all three channel flags ON but no longer auto-speaks every reply
  (behavior change: always-voice → agent-chosen).
- **FR-9 — A delegated child never speaks (#3232)**: the route answers
  `{delivered: false, reason: "delegated_turn"}` for an execution whose
  `source_channel_agent` is set — a child that inherited its parent's channel
  context only so its consent-gated completion report (§15.1h) can find the way
  back. Checked before any channel branch; this route has no proactive-consent
  check of its own, and #3232's async report-back default makes such children
  common.
- **FR-10 — Proactive voice: an addressing surface (abilityai/trinity-enterprise#700)**:
  `send_voice_reply` also takes an address — `to` (a role, the ent#606 shape of
  `send_message`) or, deprecated, `recipient_email`, never both — plus `channel`, so
  a run with no inbound conversation — a schedule, a loop, a reminder, an
  agent-to-agent task — can speak. With an address the destination is resolved
  the way `send_message` resolves it — one service rule,
  `role_addressing.resolve_single_recipient`, shared by both routes (a role that
  several people fill, or nobody fills, is refused by role and never names a
  person; `primary` with no seat reaches the agent's owner, trinity-enterprise#904,
  so a scheduled brief works on a fresh install) — then the recipient's verified chat link on that channel, never the
  execution row, and the send passes the **same gates
  as proactive text**: `db.can_agent_message_email` consent (owner, or a share
  with `allow_proactive`), the shared per-recipient hourly rate limit (one budget
  across text and voice, so voice is never the cheaper way around it), and a
  `PROACTIVE_MESSAGE` audit row (`modality: voice`). The agent + per-channel voice
  flags still apply. `execution_id` stays required — it validates the caller and
  is the #1084 dedup scope; the effect key is the resolved `(recipient email,
  channel)`, so a re-delivered turn does not double-speak. On this path a pre-send
  refusal (rate limit, no chat link) and a send that blew up (`delivery_error`)
  release the claim so a retry in the same run tries again; a provider refusal
  (`send_failed`: WhatsApp outside its 24-hour window, a Telegram user who blocked
  the bot) and a configuration miss (`no_binding`, …) stay recorded, because a retry
  fails the same way and would pay for another synthesis; `send_failed` carries
  `guidance` saying so. That scope is one execution, and a scheduler retry is a new
  execution row, so the addressed path also takes `idempotency_key` /
  `idempotency_ttl` (the ent#665 contract of `send_message`): one note per (agent,
  recipient, key) within the TTL across all runs, a suppressed call answering
  `delivered: true, sent: false, suppressed_by, first_sent_at, first_execution_id`
  plus a `suppressed` audit row. A note that did not go out never spends the key.
  Voice keys are their own namespace: a brief is a voice note and a text, and one
  name must not silence the second modality. Without an address the call is the
  in-session reply, unchanged (FR-1..FR-9): it records every delivery outcome and
  takes no key. Proactive voice delivers on **Telegram and WhatsApp**;
  Slack is refused with `proactive_channel_unsupported` (its voice path resolves a
  bot token by bound channel, not by DM) — deferred to
  abilityai/trinity-enterprise#923. Deferred too: conversation-history / Workspace
  rail persistence of a proactive note (abilityai/trinity-enterprise#922) and
  schedule-declared channel delivery, shape (b) (abilityai/trinity-enterprise#924). Refusals on this path carry
  a named `reason` plus a `guidance` sentence (#2157 pattern): `not_authorized`,
  `rate_limited`, `recipient_not_linked`, `send_failed`, `proactive_channel_unsupported`, and the
  role refusals `role_unassigned` / `role_resolves_to_several` (role-only, no person named); and an
  un-addressed call from a run with no conversation keeps `not_a_channel_turn` but
  now says how to address a recipient (abilityai/trinity#2999 AC 3).
- **FR-11 — The cost cap is a named contract**: a text longer than
  `TTS_MAX_CHARS` (default 1500) is refused before any synthesis with
  `reason: "text_too_long"`, `max_chars`, and guidance to shorten — distinct from
  `synthesis_failed` (a provider/credential miss) on both the in-session and the
  proactive path (abilityai/trinity#2999 AC 5). Long deliverables (a daily brief)
  are the caller's job to condense into a short spoken summary, then send the
  detail as text; no chunked multi-note send.
- **API**: `send_voice_reply` MCP tool → `POST /api/agents/{name}/voice-reply`
  (`AuthorizedAgentByName` + agent-scoped self-check; in-session on user-facing
  channel triggers, or addressed via `recipient_email` + `channel` from any run, FR-10); `GET/PUT /api/agents/{name}/voice-replies` extended with per-channel
  flags + `effective_voice_id`; `GET/PUT /api/settings/elevenlabs`.

### 48.2 Narrated Surfaces — the Workspace speaks, and agents know it (#2157)

**Description**: The Workspace (Client Portal) reads an agent's reply aloud
**client-side** — the browser posts the text to `POST .../client-portal/agents/{agent}/tts`
and plays the MP3 when the client switches the speaker control on. The agent
neither triggers it nor produces an artifact, so §48.1's `send_voice_reply` (an
audio artifact, messaging channels only) correctly refuses there. Agents were
told only that refusal, and generalized it into two false claims made to
clients in their own voice: that the surface is *text-only*, and that a spoken
reply requires Slack/Telegram/WhatsApp. Both are wrong; the client can be heard
where they already are.

- **FR-1 — Narrated-surface advertisement**: a portal turn's caller prompt carries
  `platform_prompt_service.build_narrated_surface_prompt()` — the counterpart to
  §48.1 FR-5, describing a **client-controlled surface affordance**, not an
  agent-invocable tool. It states the surface narrates, that the switch belongs to
  the client, and that the agent must point at the speaker control instead of
  routing the client elsewhere.
- **FR-2 — No over-correction**: the fragment must NOT imply the agent can deliver
  audio in the portal (it cannot). Promising an audio message here replaces one
  false claim with another; the fragment says so explicitly.
- **FR-3 — Platform-set from the surface**: the fragment is composed by
  `_build_portal_system_prompt` from the turn's own surface, never asserted by a
  caller, and is unreachable from the channel path (channel turns unchanged).
- **FR-4 — Truthful gating**: the fragment appears only when narration would
  actually work for that agent — the same gate the speaker control renders on, so
  it can never promise a control the client does not have.
- **FR-5 — Portal-specific tool answer**: on a portal turn `send_voice_reply`
  returns `reason: "portal_client_narrated"` (not `not_a_channel_turn`) plus a
  plain-language `guidance` string, so an agent reasoning from the tool result
  alone still answers correctly. The MCP tool surfaces `guidance` and instructs
  the agent to act on it and never quote a `reason` code to a user. The portal
  answer splits on the SAME gate the speaker control renders on (FR-6): with no
  voice configured the reason is `portal_voice_not_configured` and the guidance
  points at no control — telling a client to "switch the speaker on" when that
  control does not exist would re-make this bug facing the other way.
- **FR-6 — One voice gate for both surfaces**: narration availability =
  platform TTS key **AND** agent-level `tts_voice_replies_enabled` **AND** an
  effective voice (`tts_voice_id`, else the platform default) —
  `tts_service.resolve_voice_id()` / `resolve_voice_from_config()`, shared by the
  roster card's `voice_available`, the portal `/tts` endpoint, and the prompt
  fragment. Per-channel flags stay with the channel path (the Workspace is not a
  messaging channel). This is a **behaviour change in both directions**: an agent
  riding the platform default voice now gets a speaker control (it had none), and
  an agent whose operator turned voice off is no longer narrated (it was).
- **FR-7 — Surface stamp**: portal executions carry
  `schedule_executions.source_channel = "portal"` (`config.PORTAL_SOURCE_CHANNEL`),
  written at both creation sites (the turn and the ent#286 pre-created streaming
  row). `triggered_by="public"` is shared with public links and x402 chat and
  cannot identify the surface. It is deliberately not a messaging channel: portal
  rows carry no `source_channel_chat_id`, so channel consumers already ignore it.
- **FR-8 — Sticky client choice**: the speaker toggle persists per client+agent in
  `localStorage`, instead of resetting to off on every page load.

### 48.3 Workspace Voice Mode — the orb takes the conversation (trinity-enterprise#534; supersedes ent#440)

**Description**: An internal user starts a **real-time voice call** with an agent
from the Workspace chat they are in. Modal, the way ChatGPT's voice mode is: the
orb (the platform's Gemini Live session — `VoiceOverlay` + `useVoiceSession`,
reused) takes the conversation column, the chat is visible but inert, the
agent's canvas takes the right column, and End / Escape returns to the chat with
the call's transcript kept there as one collapsed **"Voice call · N min"** block.
Ruled 2026-09-07. OSS-core by the standing ruling, deliberately ungated.

**Supersedes ent#440.** The hands-free STT → typed-turn → TTS loop (the former
§48.3) is **retired** — one voice entry point. Two of its three reasons for not
porting the orb are moot under the rulings since (a "parallel conversation" is
the modal model wanted; the JWT-only WebSocket is only a problem for *external*
portal-token clients, and the Workspace's audience is internal users), and the
third (`run_task` cannot act as the agent) is #535. Hold-to-dictate (#2212) and
spoken replies (#2157) stay as composer affordances.

- **FR-1 — Entry**: a **Voice** control on the conversation header for platform
  sessions only, driven by the roster's `realtime_voice {available, reason}`
  (instance-level, fail-closed, named for the capability — ent#354 may add a
  second provider). Disabled WITH the reason when the instance cannot ("voice is
  turned off" / "no voice provider key"), never a dead button. Portal-token
  clients never see it. Distinct from the per-agent `voice_available` (TTS).
- **FR-1b — The `?voice=1` one-shot (#2559)**: `/workspace?agent=<name>&voice=1` starts the
  call on landing. The param alone is **not** authority: it is honoured only when
  the intent was **armed in the app** (`armVoiceAutoStart()` in
  `portalVoiceMode.js`; its only caller was `AgentHeader`'s Talk door, removed by
  trinity-enterprise#950, so today nothing in the app arms it and the param is
  always inert — the call starts from the composer's Call control), the agent actually landed, and the principal is a platform
  session. The armed flag is a module-scoped `let`, so it lives exactly as long
  as the document — a pasted, bookmarked or mailed link arrives on a fresh
  document and can never be armed, including the signed-out case where the
  sign-in click re-runs `bootstrap()` on the same document. `bootstrap()` strips
  the key once, in its `finally`, keyed on the key's **presence** (so `?voice=0`
  does not linger either) and disarms; the intent is consumed once. A
  portal-token principal is refused and shown nothing, mirroring FR-1.
- **FR-2 — Bound to the thread**: `POST /api/enterprise/client-portal/agents/{name}/voice/start`
  under the portal principal — roster membership and thread ownership evaluated
  before branching → ONE uniform 404 (off-roster, foreign thread, portal token);
  per-(user, agent) rate limit; 503 with the reason when voice is off. A
  brand-new chat gets its thread created and adopted BEFORE the call starts.
  Context = the thread's recent rows (system rows skipped, earlier spoken rows
  labelled). `/stop`, `/ws/voice/{id}` and `/panel` are the shared OSS routes.
- **FR-2b — The socket credential (trinity-enterprise#595)**: the voice socket
  authenticates with a single-use, short-lived credential; no session token
  appears in any URL. The start response carries `websocket_ticket` (≤ 30 s,
  one use, bound to the new call and its caller) and is `Cache-Control:
  no-store`; the client sends it as the socket's first frame and starts the
  mic only after the server's `auth_ok` (runtimes.md VOICE-002). The
  credential comes from the same Workspace-authorized start request, so a
  Workspace-only account still gets a call; the resolved platform user must be
  an interactive session (MCP keys are refused), and a portal-token client is
  still the uniform 404. Every failure — an expired or reused credential, a
  stale tab, the ticket store being unavailable — reaches the person as words
  ("Start a new call", "Reload this page"), never a silent orb.
- **FR-3 — Transcript, written as it goes**: each completed turn is inserted by
  the worker holding the live socket as an `enterprise_portal_messages` row
  with `source='voice'` and `voice_call_id`; the call closes with one `system`
  label row (+ how it ended) and `touch_portal_session`; a call with no turns
  writes nothing; `/stop` never writes for this surface. Save-at-end was
  rejected (two-worker double write, restart loss). The chat folds a call's rows
  into one block **keyed on the call id**, placed where the call started —
  robust to the 100-row history window and to typed turns landing mid-call.
  The Agent Detail chat is untouched.
- **FR-3b — One timeline, and the agent knows what was said (#2694)**: the
  thread is read as a window of **typed turns** (the newest 100, plus every
  spoken row of the calls among them, under a row ceiling that reports itself
  as `truncated`), so a long call never pushes the typed turns before it off
  the screen and the call block sits where the call happened — live, after a
  reload, after a chat switch. The first typed turn after a call carries the
  call's content whether it resumes the agent's live session or starts cold:
  the platform-written rows since the agent's last typed reply (spoken turns,
  labelled as spoken; the call's label as a bracketed marker, never as the
  agent's words) are prefixed to a resumed turn; the cold replay carries them
  in the same form. One total character budget covers a whole 30-minute call;
  anything trimmed is named by count. A call cannot start while a typed reply
  is still being written, and a typed turn cannot start while a call is on
  (both 409, unbilled, after the uniform 404), so no reply lands mid-call once
  the audio bridge is up — and a call whose audio socket never opens never
  holds the thread: the live-call marker is an owned lease armed by the bridge
  at connect, not by the start (#2700).
- **FR-4 — Modal**: while the call is on, New chat, the picker, star, Reset, the
  tabs, attach, mic, textarea and Send are inert; the speaker toggle is hidden;
  one status line names the orb state / the tool at work and the way out;
  Escape ends the call; the shell refuses sidebar / ⌘J navigation; a
  route-driven change or an unmount ends the call gracefully with the
  transcript kept.
- **FR-5 — Canvas column**: orb 40 / canvas 60 (the retired page's split) at
  `sm+`; the column reads the voice panel route through `CanvasPanel`,
  refetching on each panel `tool_result` frame + a 3 s safety poll. The call
  writes at `operator`; a platform principal reads every canvas audience in the
  Workspace so the rail shows the same board after the call. Below `sm` the orb
  has the stage (mobile: trinity#710).
- **FR-6 — Cap with words**: `WORKSPACE_VOICE_MAX_DURATION` (default 1800 s,
  env, compose-wired). At T-30 s the model is asked out loud to wrap up; at the
  cap the call ends with `end_reason="cap"`, carried on the `status` frame and
  in the label row — never a silent drop. Requires the session to outlive the
  provider connection: compression + resumption on every session, reconnect on
  `go_away`.
- **FR-7 — Barge-in, Mute, End, tool badge**: the shared orb component
  (`components/chat/VoiceOverlay.vue`), whose **only** front door is this one
  since #2559 — Agent Detail's chat-panel mount of it is retired.
- **FR-8 — Degradation, with words**: mic denied, insecure origin, no key,
  disabled, provider error, connection closed, cap reached → a named reason in
  the status line (or the failed-start line) and the chat unblocked. A `saved`
  frame after persistence tells the client when to reload; End always works.
- **FR-9 — Out of scope**: rooms; acting as the agent (#535); the external
  projection (#285/#446); provider choice (#354, seam kept provider-neutral).

### 48.5 Workspace Direct calls — every spoken turn goes to the agent (trinity-enterprise#1046)

A second way to take a Workspace call. Today's call (§48.3) has a realtime model
answering and consulting the agent; a **Direct** call has no model in the path:
speech-to-text, the agent's ordinary Workspace turn, text-to-speech of the agent's
own reply. Live stays the default and is unchanged.

- **FR-1 — Entry**: two buttons in the composer, one per call: Live (waveform) and
  Direct (handset). An unavailable one is disabled with its reason; while one call is
  on, its button ends it and the other says so. During a Direct call, one fixed-height
  strip shows four bars (the state), one short word, one detail line (a notice, what was
  heard, the tool at work, or the slow-runtime wait), a mute icon and a red hang-up.
- **FR-2 — Same turn as typing**: a spoken turn goes through the route a typed message
  uses (`POST …/chat/stream`), so its limits, idempotency, gates, attachments and
  attribution are the typed path's. The call's socket only hears and speaks.
- **FR-3 — Harness-agnostic speech**: every reply is spoken from the finished turn on
  every runtime. Where a runtime streams its messages, speech starts earlier and the
  persisted reply is reconciled so nothing is said twice and no tail is lost. A runtime
  without a stream says so in the strip's detail line. A reply with nothing to read
  aloud (only code, a table or links) says "The reply is in the chat." rather than
  nothing.
- **FR-4 — The live thread stays live**: during a Direct call the thread and composer
  work. A typed message is sent normally and spoken back. Rows land as they happen;
  after the call they fold into one call block.
- **FR-5 — Barge-in**: talking over the agent pauses playback; if it was real speech the
  running turn is cancelled through the terminate primitive and the new words run next.
  Echo of the agent's own voice resumes playback.
- **FR-5a — Stopping the agent (trinity-enterprise#1087)**: the person can stop the agent
  mid-reply without hanging up, by voice or by hand, and the call returns to listening.
  - A whole short stop phrase ("stop", "wait", "hold on", "never mind", …) said while
    there is something to stop silences the agent, cancels its turn, and is never sent
    as a turn. With nothing to stop the same words go to the agent. While an approval
    waits, "stop" and "cancel" answer it **no**.
  - Over playback, the speech bar follows the agent's own output level (linear RMS), so a
    normal voice is heard over a quiet passage and the agent's echo is not taken for speech.
  - The call strip carries a Stop control, always present, disabled with "Nothing to
    stop" when idle. The composer's Stop on a Direct call silences the voice too.
  - Escape silences the agent while its voice is playing and never cancels a turn;
    with nothing playing it ends the call (a running turn keeps going, as on hang-up).
  - A stop reaches the run being spoken, including an approved run that is not the
    composer's own turn. Words queued behind it, a transcript already in flight and audio
    already on the wire are dropped. An approval prompt cut off by a stop is answered on
    its card, never by a later spoken yes.
  - The strip says "Stopped." or, when the reply had finished and only its audio was cut,
    "Stopped. The full reply is in the chat."
- **FR-6 — Approvals are Trinity's asks**: an ask raised in the turn appears as the
  normal chat card and is read aloud. A whole short yes or no answers it through the
  person's own answer route, so the Inbox is the record. Anything else runs as the next
  turn and the ask stays open. Per-tool prompts are out of scope.
- **FR-7 — Words on failure**: no speech key, speech-to-text failure, speech failure and
  turn failure each have a fixed line. Nothing spoken is a paraphrase of the agent.
- **FR-8 — One call per thread**: a Live call and a Direct call cannot overlap on a thread.
- **FR-9 — Settings**: admin toggle (default on) and provider (`auto`, `gemini`,
  `elevenlabs`) under Settings → Voice, resolved at call time, with a readiness line
  and a disclosure that audio and transcripts go to the chosen provider.
- **FR-10 — Timing**: each turn reports transcription time and time to first audio.
- **FR-11 — Out of scope**: portal-token clients (no platform JWT, same as §48.3), mobile
  layout, rooms, and a hosted speech path, for which `SpeechProvider` instances are the seam.

### 48.4 Workspace Projects — the open-core surface (trinity-enterprise#661)

**Description**: An internal user runs sustained work as a **project**: a
record that links the Workspace chats and rooms where the work happens, with
members and the agents that may work on it. The record and its rules are a
private module; this section is the edition-agnostic surface it needs.

- **FR-1 — Capability on the roster**: `projects_available` is true only when
  the module is entitled AND the principal is a platform user or an outside
  client invited to a project (asked through the `portal_capabilities` seam,
  since the core holds no invitations). Fails closed on an older backend, a
  failed read, or an uninvited outside client.
- **FR-2 — Turn-context seam**: a provider registry both Workspace composers
  call on every turn (chat: resumed and cold arms; room: ahead of the file
  manifest). The platform fills the context from the chat row or room,
  including whether the audience is internal. No provider → no change.
- **FR-3 — Addressed gate asks**: a platform (`gate`) raise may name exactly
  one addressee; an agent's raise may not.
- **FR-4 — Workspace UI, gated on FR-1**: a Projects list across agents, a
  project page (goal, status, steward, my chats, others' chats as a count only,
  agents with consent state, members, rooms), a rail tab for the current agent,
  and chat-header controls (link, detach, make a project) — never in Main.
- **FR-5 — Agent tools over MCP**: `list_projects` / `get_project` (with the
  recent log and open tasks), `list_project_tasks`, `get_project_log`,
  `create_project_task`, `update_project_task`, `add_project_task_note`,
  `add_project_log_entry`, `link_to_project` (a file, report, decision or an
  ask it raised), and for a steward agent `get_steward_digest` /
  `set_project_health`. License-blind (404 = no module, string 403 =
  unlicensed); an agent reaches only projects it is active on, and only in a
  turn whose audience is internal: every call forwards the platform-supplied
  `X-Trinity-Execution-Id` (#2392), never a tool parameter, and a refusal is a
  coded 403 the agent can relay.
- **FR-6 — v2 Workspace surface, gated on FR-1**: a project page with Tasks
  (the ent#673 fields and status set), an append-only Log, and Files & reports
  (link a file, report or decision you can already see; the creator may share
  a file or report with guests); guest invites and a narrow guest view; a
  one-shot import of a folder project from an agent; a room-header link
  control; editing name, goal, steward and tracker; and **Wrap up** in a
  linked chat, which asks the agent to record the chat's outcomes itself.
- **FR-7 — v3 hub surface, gated on FR-1**: on a project's Overview, its
  health (on track / at risk / off track and a line, set by its steward or
  creator), where it stands (tasks by status, and what needs attention, each
  opening Tasks), the declared agent metrics a member picked (value, a small
  trend, and the platform's one stale verdict), and **Needs you**: the
  viewer's own open asks on the project as Inbox-style list rows (agent,
  when, one-line title — never the ask's body, #3574), each answered in place
  behind **Answer** with the Inbox's component (`PortalAsks` narrowed by
  `askIds` — it can only narrow the viewer's own list) or opened selected in
  the Inbox, with everyone else's as a count; the hub's cards size to their
  own content, never to a neighbour's. The Projects list shows
  health and an attention count per row, and an **I steward** tab lists what
  needs the steward across their projects. Guests see none of it. An ask an
  agent raises over MCP records the raising turn from the same
  platform-supplied `X-Trinity-Execution-Id` (only when it is that agent's own
  execution, winning over an agent-written `context.execution_id`), which is
  how an ask raised in a project's chat is found on the project.
- **FR-8 — the page's information design (#3692, #3694,
  trinity-enterprise#896)**: the goal, task objectives and log entry bodies
  are agent markdown and render through the Workspace's one sanitized
  renderer, never printed raw. The Overview is one layout with a fixed column
  rhythm — a main stack and a side stack whose widths hold from top to bottom,
  cards stacking within their column so a short card leaves no gap beside a
  tall neighbour, and an expanded ask resizing only its own column. It leads
  with **Continue**: my newest linked chat with an agent on the project, or
  **Start with** the first agent I can use, the other usable agents one click
  away; with no linked chat the empty state says what follows ("Start with
  <agent>, and it will record what it does here"); with no agent, add one in
  Members & access. One dismissable line, below Continue, says how a project moves (linked
  chats build it up, agents record outcomes in the Log, the steward checks on
  it). A **Steward** card replaces the header label: for an agent steward,
  health, the last sweep (its last digest read, stamped by the private module),
  and its schedule said honestly — no sweep scheduled / next run (when the
  viewer's roster carries the agent) / scheduled without a time / unreadable —
  with a line saying the platform does not run it; for a person steward,
  health and what waits on them (tasks to verify, stuck tasks) and, for the
  steward themself, the way to **I steward**. The Tasks tab states the
  verification rule where it applies, and a pending-verification row carries
  **Confirm** for contributors on a live project.
