# Feature: Telegram Bot Integration (TELEGRAM-001, TGRAM-GROUP)

## Overview
Per-agent Telegram bots with 1:1 agent-to-bot mapping, enabling users to chat with Trinity agents via Telegram DMs and group chats. Agents are shareable via `t.me/BotUsername` links. In groups, agents respond to @mentions and direct replies.

## User Story
As an agent owner, I want to connect a Telegram bot to my agent so that external users can interact with it via Telegram without needing a Trinity account.

## Entry Points
- **API (configure)**: `PUT /api/agents/{name}/telegram` — bind a bot token to an agent
- **API (webhook)**: `POST /api/telegram/webhook/{webhook_secret}` — receive Telegram updates (public, no JWT)
- **API (status)**: `GET /api/agents/{name}/telegram` — check binding status (includes group_count)
- **API (delete)**: `DELETE /api/agents/{name}/telegram` — remove bot binding
- **API (test)**: `POST /api/agents/{name}/telegram/test` — send test message or verify bot
- **API (groups)**: `GET /api/agents/{name}/telegram/groups` — list group configs (TGRAM-GROUP)
- **API (group update)**: `PUT /api/agents/{name}/telegram/groups/{id}` — update trigger mode / welcome settings
- **API (group delete)**: `DELETE /api/agents/{name}/telegram/groups/{id}` — deactivate group config

## Architecture

### Phase 0: Adapter Generalization

Before Telegram was added, the message router had 6 Slack-specific hardcodings. These were replaced with abstract adapter methods on the `ChannelAdapter` base class:

- `src/backend/adapters/base.py` — Added abstract methods:
  - `channel_type` (property) — `"slack"` or `"telegram"`
  - `get_rate_key(message)` — rate-limit key per sender
  - `get_session_identifier(message)` — session key for conversation persistence
  - `get_source_identifier(message)` — audit trail identifier
  - `get_bot_token(message)` — resolve the bot/app token for responses
- `src/backend/adapters/message_router.py` — All 6 hardcodings replaced with `adapter.channel_type`, `adapter.get_rate_key()`, etc.
- `src/backend/adapters/slack_adapter.py` — Added backward-compatible overrides of the new methods

### Layer Diagram

```
Telegram Bot API
    |
    v (HTTP POST)
FastAPI: POST /api/telegram/webhook/{webhook_secret}
    |
    v
routers/telegram.py:55 → handle_telegram_webhook()
    |
    v
TelegramWebhookTransport.handle_webhook()
    |  - Resolve binding by webhook_secret
    |  - Validate X-Telegram-Bot-Api-Secret-Token header
    |  - Dedup by update_id
    |  - Inject _bot_id + _agent_name into update dict
    v (asyncio.create_task — returns 200 immediately)
TelegramWebhookTransport._process_update()
    |  - Commands (/start, /help, /reset) → direct response
    |  - Regular messages → on_event(update)
    v
ChannelTransport.on_event() (base.py:52)
    |
    v
TelegramAdapter.parse_message(update)
    |  - Extract text, media context, user/chat IDs
    |  - Build NormalizedMessage with metadata
    v
ChannelMessageRouter.handle_message(adapter, message)
    |  - Resolve agent, bot token, rate limit
    |  - Check container status
    |  - Get/create session
    |  - Build context prompt
    |  - Send typing indicator
    |  - Execute via TaskExecutionService
    |  - Persist messages
    v
TelegramAdapter.send_response()
    |  - Convert markdown → Telegram HTML
    |  - Split at 4096 char limit
    |  - POST sendMessage to Telegram Bot API
    v
User receives response in Telegram
```

## Backend Layer

### Router: `src/backend/routers/telegram.py`

Two routers are registered in `main.py:523-524`:

**Public router** (`/api/telegram`):
- `POST /webhook/{webhook_secret}` (line 54) — Receives Telegram updates. No JWT auth; validated by webhook secret in URL + `X-Telegram-Bot-Api-Secret-Token` header. Always returns 200 to prevent Telegram retries.

**Authenticated router** (`/api/agents`):
- `GET /{agent_name}/telegram` (line 95) — Returns binding status (bot_username, bot_id, webhook_url, bot_link, configured flag, `public_url_set`). No token decryption. The stored `webhook_url` column is never cleared, so it is returned only when it sits under the current normalised Public URL (`get_public_chat_url_setting()`); otherwise `webhook_url` is `null`.
- `PUT /{agent_name}/telegram` (line 116) — Configure bot. Validates token format (`id:secret`), calls `getMe` API, checks bot_id uniqueness across agents, creates encrypted binding, registers webhook if `public_chat_url` is set. If `public_chat_url` is unset, the binding is still created (the UI "Connected (no webhook)" state handles this), and the response includes a `warning` field explaining that delivery will start automatically once the URL is saved. Back-fill is triggered by saving the setting — see "Back-fill on setting save" below.
- `DELETE /{agent_name}/telegram` (line 190) — Calls Telegram `deleteWebhook`, then deletes binding + chat links from DB.
- `POST /{agent_name}/telegram/test` (line 211) — Without `chat_id`: verifies the bot via `getMe`, then checks delivery via `_ensure_webhook` (ent#1189): reads Telegram's `getWebhookInfo`; when Telegram holds no webhook or one for another URL, registers it under the current normalised Public URL (`set_webhook`); a matching webhook with `last_error_message` and pending updates counts as not delivering. Returns `ok`, `message`, `webhook_registered`, `webhook_error` (reason string, never the bot token) and `bot_info`. With `chat_id`: sends test message.

### Transport: `src/backend/adapters/transports/telegram_webhook.py`

`TelegramWebhookTransport` extends `ChannelTransport`:
- `start()` / `stop()` — the transport is passive (FastAPI endpoint handles requests). `start()` sweeps album buffers a restart left in Redis, now and once more after the orphan window; `stop()` cancels pending album timers (ent#934, see **Albums** below).
- `handle_webhook(request, webhook_secret)` (line 34) — Core inbound handler:
  1. Resolve binding by `webhook_secret` via DB
  2. Validate `X-Telegram-Bot-Api-Secret-Token` header
  3. Parse JSON body
  4. Dedup by `update_id`: each id is claimed once per bot (`SET NX` on `trinity:telegram:update:{binding_id}:{update_id}`, 24 h), falling back to `update_id <= last_update_id` when Redis is unavailable (ent#934)
  5. Advance `last_update_id` in DB (forward only — `WHERE last_update_id < :id`)
  6. Inject `_bot_id` and `_agent_name` into update dict
  7. `asyncio.create_task(_process_update(...))` — returns 200 immediately
- `_process_update(update, binding)` — Commands are handled directly; an album item (`media_group_id`, not from a bot) is buffered (see **Albums**); everything else goes through `on_event()` → adapter → router pipeline.
- `_flush_album(updates, recovered)` — merges a flushed album with `telegram_adapter.merge_album_updates` and sends it through `on_event()` once.

### Albums (ent#934)

Telegram sends an album (2–10 photos, documents, videos or audio files sent together) as **one update per item**, all sharing a `media_group_id` that is unique only within the chat, with the caption on one item. The Bot API has no way to fetch an album, so the items are collected as they arrive and reach the agent as **one** turn.

- **Buffer**: `adapters/transports/inbound_coalescer.py::InboundCoalescer`, in **Redis** — production runs `uvicorn --workers 2`, and the items of one album are separate webhook POSTs that land on either worker. Key: `trinity:telegram:album:{binding_id}:{chat_id}:{media_group_id}` (`:items` list, `:seq` counter, `:flushed` tombstone), plus an `:open` sorted set for the sweep and the per-binding cap.
- **When it flushes**: `ALBUM_FLUSH_WINDOW_S` (1.5 s) after the album's **last** item — every item re-arms it — or at once at `ALBUM_MAX_ITEMS` (10). Each arrival arms a timer on the worker that received it with its own `seq`; a timer drains only if `seq` is still its own (WATCH + MULTI), so exactly one worker sends the album, with no leader lease.
- **Merge**: `telegram_adapter.merge_album_updates` orders items by `message_id` (arrival order is not stable), keeps the first item as the base, takes the caption and `caption_entities` from whichever item has them, and a reply-to / forum topic from any item. `_extract_files` returns every item's files in order (largest photo size each); `_extract_media_context` writes one line — `[User sent an album of 3 photos: <caption>]`, or `[User sent an album of 4 items (2 photos, 1 document, 1 video): <caption>]` plus the document names and a note that videos/audio are not readable. `metadata.album_size` = N.
- **Group trigger rules** are decided once, on the merged message (`parse_message`), so a tagged caption on any item triggers one turn with every file, and an untagged album in a mention-mode group is observed once as a unit. `_is_bot_mentioned` reads `caption` / `caption_entities` as well as `text` / `entities` — before ent#934 a tag in a caption (album or single photo) was never seen.
- **Never silent**: a Redis error hands the item back to the normal path (one turn, today's behaviour) after a best-effort flush of what was buffered; an item that arrives after its album flushed becomes its own turn (INFO log); an oversized item (>64 KB of JSON) or a 51st open album on one bot is not buffered (WARN). A failed drain is retried three times, then left for the sweep (ERROR log).
- **Restart**: buffered items survive in Redis. `start()` sweeps albums with no live timer, and sweeps once more 11.5 s later (`orphan_after_ms` + window — an album buffered just before a restart is too young for the first sweep, and no further item may arrive); any later add also sweeps, throttled. One younger than 60 s is delivered (`recovered`), an older one is dropped with a WARN naming the `media_group_id` and item count. Both workers sweep; the drain is one WATCH/MULTI, so the album is delivered once. The 50-open-albums cap per bot is check-then-act and can overshoot by one album per worker (accepted).
- **Rate limits / uploads**: one album is one message for the per-user rate limit and one upload for the 5-per-window file limit (before, items 6–10 of an album were refused). The per-turn caps still apply — `CHANNEL_MAX_FILES` 10 and a 10 MB total for images; an image past the total is skipped and named as skipped in the agent's context.
- **Privacy Mode**: in a group with Privacy Mode on, Telegram only delivers messages that mention the bot, so the untagged items of a tagged album may never arrive. Nothing on the backend can recover them.

**Webhook lifecycle functions** (module-level):
- `register_webhook(agent_name, public_url)` — Calls Telegram `setWebhook` with URL + secret_token + `allowed_updates: ["message", "my_chat_member", "chat_member"]`. Updates `webhook_url` in DB on success.
- `delete_webhook(agent_name)` — Calls Telegram `deleteWebhook`.

### Adapter: `src/backend/adapters/telegram_adapter.py`

`TelegramAdapter` implements `ChannelAdapter`:

**Identity and routing** (used by message_router):
- `channel_type` → `"telegram"`
- `get_rate_key()` → `telegram:{bot_id}:{sender_id}`
- `get_session_identifier()` → `{bot_id}:{sender_id}:{chat_id}`
- `get_source_identifier()` → `telegram:{bot_id}:{sender_id}`
- `get_bot_token()` → decrypts from DB via `db.get_telegram_bot_token(agent_name)`

**Message processing**:
- `parse_message(raw_event)` (line 66) — Extracts text + media context from Telegram Update. Skips bot messages. Returns `NormalizedMessage` with metadata including `bot_id`, `agent_name`, `username`, media flags.
- `send_response(channel_id, response, thread_id)` — Converts Markdown to HTML and sends ordered chunks via `sendMessage`. The shared router keeps Telegram code blocks inline rather than extracting attachment placeholders.
- `indicate_processing(message)` (line 158) — Sends `typing` chat action.

**Bot commands** (line 168):
- `/start` — Welcome message with agent name
- `/help` — Capabilities list (text, photos, documents)
- `/reset` — Clears conversation session via `db.clear_public_chat_session()`

**Message formatting**:
- `_markdown_to_html()` (line 274) — Converts `**bold**`, `*italic*`, `` `code` ``, `~~strike~~` to Telegram HTML tags
- `_split_message()` — Splits at paragraph/sentence/word boundaries with a conservative 4096 UTF-16-unit budget including markup. Tags and HTML entities remain whole; open tags are closed/reopened. Pathological markup that leaves no room for content falls back to escaped plain text.
- `_extract_media_context()` (line 327) — Generates descriptive context for photos, documents, stickers, locations, voice, video

### Media Service: `src/backend/services/telegram_media.py`

- `download_telegram_file(bot_token, file_id)` (line 29) — Two-step download: `getFile` → download from file path. **SSRF prevention**: hostname must be `api.telegram.org` (line 71). **Size limit**: 20MB (line 58).
- `process_voice(bot_token, voice)` (line 170) — **NEW (Issue #318)**: Downloads OGG voice message and transcribes via Gemini API. **Limits**: 5 minutes max duration, 10MB max size. Returns `🎙️ "transcribed text"` or error placeholder. Falls back to placeholder if GEMINI_API_KEY not configured.
- `_transcribe_audio_gemini(audio_data, mime_type)` (line 220) — Internal: Calls the configured Gemini model (`GEMINI_TRANSCRIPTION_MODEL`, default `gemini-3.5-flash`, env-overridable — #1130) with inline audio for transcription.

### Message Router: `src/backend/adapters/message_router.py`

The `ChannelMessageRouter` is channel-agnostic. For Telegram messages it follows the same 14-step pipeline as Slack:

1. Resolve agent via `adapter.get_agent_name()`
2. Resolve bot token via `adapter.get_bot_token()`
2b. **Voice transcription (Telegram only)**: If `raw_message` contains `voice`, call `process_voice()` and replace placeholder in message text with transcription (Issue #318)
3. Rate limit via `adapter.get_rate_key()` (30 msgs / 60s default)
4. Check agent container status
5. Handle verification (default: always verified for Telegram)
6. Get/create session via `adapter.get_session_identifier()`
7. Build context prompt from session history
8. Show typing indicator via `adapter.indicate_processing()`
9. Execute via `TaskExecutionService` with restricted tools (default: `WebSearch,WebFetch` only)
10. Show completion indicator
11. Persist user + assistant messages in session
12. Send response via `adapter.send_response()`
13. Post-response hook via `adapter.on_response_sent()`

### Startup: `src/backend/main.py:355-385`

On backend startup:
1. Create `TelegramAdapter` and `TelegramWebhookTransport` instances
2. Call `transport.start()` (no-op for webhook transport)
3. Set transport reference on router module via `set_webhook_transport()`
4. Store transport on `app.state.telegram_transport`
5. **Webhook reconciliation**: If `public_chat_url` is set, iterate all bindings and call `register_webhook()` for each. This ensures webhooks are re-registered after backend restarts or URL changes.

On shutdown (`main.py:432-437`): calls `transport.stop()`.

### Back-fill on `public_chat_url` save (`routers/settings.py`)

When an admin saves `public_chat_url` via `PUT /api/settings/{key}`, the handler calls `_backfill_telegram_webhooks(new_url)` after the setting write succeeds. The helper iterates `db.get_all_telegram_bindings()` and invokes `register_webhook(agent_name, new_url)` for each. This is idempotent (Telegram's `setWebhook` replaces any existing registration) and self-healing — bindings created before a public URL was configured automatically start receiving messages as soon as the URL is saved, without requiring the admin to remove and re-add the bot.

Failures during back-fill are logged (`logger.warning`) but not raised: the setting write has already succeeded, and a single bad binding (network blip, expired token) must not block others or the API response. The reconciliation loop in `main.py` startup re-runs on the next backend restart and catches any stragglers.

## Data Layer

### Database Tables

Created by migration `telegram_bindings` in `src/backend/db/migrations.py:913-958`:

**`telegram_bindings`** — one bot per agent (1:1 mapping):
| Column | Type | Notes |
|--------|------|-------|
| id | INTEGER PK | Auto-increment |
| agent_name | TEXT UNIQUE | Links to agent |
| bot_token_encrypted | TEXT | AES-256-GCM via `CredentialEncryptionService` |
| bot_username | TEXT | e.g. `MyAgentBot` |
| bot_id | TEXT UNIQUE | Telegram bot user ID |
| webhook_secret | TEXT | `secrets.token_urlsafe(32)` — URL path component |
| webhook_url | TEXT | Full registered webhook URL |
| telegram_secret_token | TEXT | `secrets.token_urlsafe(32)` — header validation |
| last_update_id | INTEGER | For dedup (skip updates <= this) |
| created_at | TEXT | ISO timestamp |
| updated_at | TEXT | ISO timestamp |

Indexes: `agent_name`, `bot_id`, `webhook_secret`

**`telegram_chat_links`** — tracks Telegram users per bot:
| Column | Type | Notes |
|--------|------|-------|
| id | INTEGER PK | Auto-increment |
| binding_id | INTEGER FK | References `telegram_bindings(id)` |
| telegram_user_id | TEXT | Telegram user ID |
| telegram_username | TEXT | Optional @username |
| session_id | TEXT | Public chat session reference |
| message_count | INTEGER | Inbound DMs from this client; incremented by `record_inbound()` (#1533). Not backfilled — counting starts at deploy |
| created_at | TEXT | ISO timestamp |
| last_active | TEXT | ISO timestamp; `record_inbound()` is its only live writer (#1533) |

Unique constraint: `(binding_id, telegram_user_id)`

### Database Operations: `src/backend/db/telegram_channels.py`

`TelegramChannelOperations` class with methods:
- `create_binding()` — UPSERT with encrypted token, generates webhook_secret + telegram_secret_token
- `get_binding_by_agent()` / `get_binding_by_bot_id()` / `get_binding_by_webhook_secret()` — Lookups (token NOT decrypted)
- `get_decrypted_bot_token()` — Decrypts via `CredentialEncryptionService`
- `get_all_bindings()` — For webhook reconciliation on startup
- `update_webhook_url()` / `update_last_update_id()` — Field updates
- `delete_binding()` — Cascading delete of chat links + binding
- `record_inbound()` — Single atomic `INSERT … ON CONFLICT DO UPDATE` per delivered inbound DM (#1533): creates the chat link on the client's first message, then bumps `message_count`, refreshes `last_active`, and `COALESCE`s in a newly-known `telegram_username`. Called from `TelegramAdapter.record_inbound_activity` via the router's step-5c hook — after the access gate, never for group messages

### Delegation: `src/backend/database.py:1296-1330`

The `Database` singleton delegates all Telegram operations to `TelegramChannelOperations`:
- `db.create_telegram_binding()` → `_telegram_channel_ops.create_binding()`
- `db.get_telegram_binding()` → `_telegram_channel_ops.get_binding_by_agent()`
- `db.get_telegram_binding_by_bot_id()` → `_telegram_channel_ops.get_binding_by_bot_id()`
- `db.get_telegram_binding_by_webhook_secret()` → `_telegram_channel_ops.get_binding_by_webhook_secret()`
- `db.get_telegram_bot_token()` → `_telegram_channel_ops.get_decrypted_bot_token()`
- `db.get_all_telegram_bindings()` → `_telegram_channel_ops.get_all_bindings()`
- `db.update_telegram_webhook_url()` → `_telegram_channel_ops.update_webhook_url()`
- `db.update_telegram_last_update_id()` → `_telegram_channel_ops.update_last_update_id()`
- `db.delete_telegram_binding()` → `_telegram_channel_ops.delete_binding()`
- `db.record_telegram_inbound()` → `_telegram_channel_ops.record_inbound()`

## Security

### Token Encryption
Bot tokens are encrypted at rest using AES-256-GCM via `CredentialEncryptionService` (same pattern as Slack tokens). The `_encrypt_token()` / `_decrypt_token()` methods in `TelegramChannelOperations` wrap the token in `{"bot_token": token}` before encryption.

### Webhook Authentication (dual layer)
1. **URL secret**: `webhook_secret` (32-byte URL-safe token) in the webhook URL path prevents enumeration
2. **Header secret**: `X-Telegram-Bot-Api-Secret-Token` header (separate 32-byte token) — Telegram sends this header with every update; transport validates it matches the stored `telegram_secret_token`

### SSRF Prevention
`telegram_media.py:71` — File download URLs are validated: `parsed.hostname` must equal `api.telegram.org`. This prevents a malicious file_path from redirecting downloads to internal services.

### Tool Restrictions
The message router restricts public channel users to `WebSearch,WebFetch` by default (configurable via `channel_allowed_tools` setting). No `Read`, `Bash`, `Write`, or `Edit` tools — prevents credential exfiltration from agent containers.

### Update Deduplication
Each `update_id` is claimed once per bot in Redis (`SET NX`, 24 h TTL) — Telegram delivers over up to 40 parallel connections and documents that updates can arrive out of order, so the old "`update_id <= last_update_id` is a duplicate" rule dropped real updates that lost the race (album items, ent#934). With Redis unavailable the `last_update_id` watermark is the fallback; its write only moves forward.

### Bot-Agent Uniqueness
- `agent_name` is UNIQUE in `telegram_bindings` — one bot per agent
- `bot_id` is UNIQUE — one agent per bot (checked at `routers/telegram.py:154`)

## Error Handling

| Error Case | HTTP Status | Message | Location |
|------------|-------------|---------|----------|
| Invalid token format | 400 | Invalid bot token format | `telegram.py:132` |
| Token fails getMe | 400 | Invalid bot token: {description} | `telegram.py:142` |
| Telegram API unreachable | 502 | Could not reach Telegram API | `telegram.py:151` |
| Bot bound to other agent | 409 | This bot is already bound to agent '{name}' | `telegram.py:157` |
| No binding found (DELETE) | 404 | No Telegram binding found | `telegram.py:198` |
| No binding found (test) | 404 | No Telegram binding found or token decryption failed | `telegram.py:220` |
| Unknown webhook_secret | 200* | `{"ok": false}` | `telegram_webhook.py:43` |
| Invalid header token | 200* | `{"ok": false}` | `telegram_webhook.py:49` |
| Reply rate limited by Telegram | Retry once | Honors integer `retry_after` from 0–30 seconds; longer or malformed waits stop delivery without an early retry | `TelegramAdapter._send_message` |
| HTML parse failure | Retry | Falls back to plain text; the same chunk can still use its one rate-limit retry | `TelegramAdapter._send_message` |
| Reply chunk unconfirmed | Stop | Reply and proactive loops stop before later chunks; proactive delivery reports failure. No replay within this Telegram channel attempt | `TelegramAdapter.send_response`, `ProactiveMessageService._deliver_telegram` |
| Agent container not running | 200 | "I'm not available right now" | `message_router.py:143` |
| Task execution timeout | 200 | "That took too long" | `message_router.py:201` |

*Webhook always returns 200 to Telegram to prevent automatic retries.

## Testing

### Prerequisites
- Backend running (`./scripts/deploy/start.sh`)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- `public_chat_url` setting configured (Settings page → Platform section, or `PUT /api/settings/public_chat_url`)
- At least one agent running

### Test Steps

1. **Configure bot**
   **Action**: `PUT /api/agents/{agent}/telegram` with `{"bot_token": "123:ABC"}`
   **Expected**: 200 with `configured: true`, `bot_link: "https://t.me/..."`, webhook registered
   **Verify**: `GET /api/agents/{agent}/telegram` returns binding info

2. **Test bot connectivity**
   **Action**: `POST /api/agents/{agent}/telegram/test` with `{}`
   **Expected**: `{"ok": true, "bot_info": {...}}`

3. **Send message via Telegram**
   **Action**: Open `t.me/BotUsername`, send a text message
   **Expected**: Bot shows typing indicator, then responds with agent output
   **Verify**: Check backend logs for `[ROUTER:telegram]` entries

4. **Bot commands**
   **Action**: Send `/start`, `/help`, `/reset` in Telegram
   **Expected**: Each returns its formatted HTML response

5. **Duplicate bot prevention**
   **Action**: Try to bind the same bot to a different agent
   **Expected**: 409 Conflict

6. **Remove bot**
   **Action**: `DELETE /api/agents/{agent}/telegram`
   **Expected**: Webhook deleted from Telegram, binding removed from DB
   **Verify**: `GET /api/agents/{agent}/telegram` returns `configured: false`

## Frontend Layer

### Component: `src/frontend/src/components/TelegramChannelPanel.vue`

Self-contained panel rendered in the Agent Detail → **Settings › Channels** via `SharingPanel.vue`. Mirrors the `SlackChannelPanel.vue` pattern.

**Props**: `agentName` (String, required)

**States**: `loading`, `connecting`, `disconnecting`, `verifying`, `accessDenied`

**Data model**:
```javascript
binding = {
  configured: boolean,
  bot_username: string,
  bot_id: string,
  webhook_url: string | null,
  bot_link: string | null
}
```

**UI States**:

| State | Display |
|-------|---------|
| Loading | Spinner |
| Access denied (403) | "Only the agent owner can manage..." |
| Disconnected | Token input (`type="password"`) + "Connect Bot" button + BotFather link |
| Connected | Green dot, `@bot_username`, t.me link, Verify + Disconnect buttons |
| Connected (not delivering) | Warning when, after Verify, `webhook_registered` is false (Telegram's record), or before Verify, `webhook_url` is null. No Public URL: admins get a link to Settings → General, other users are told to ask an admin. Public URL set: asks to check it is reachable over HTTPS and press Verify. Shows Verify's `webhook_error` as "Last attempt". The Verify result is cleared on connect and disconnect. |

**API calls** (via `api.js` — Invariant #7):
- `GET /api/agents/{name}/telegram` → load binding status
- `PUT /api/agents/{name}/telegram` → connect bot (sends `{ bot_token }`)
- `DELETE /api/agents/{name}/telegram` → disconnect bot
- `POST /api/agents/{name}/telegram/test` → verify bot (getMe, then getWebhookInfo; registers the webhook when missing or stale)

**Security**:
- Token input is `type="password"` (masked in DOM)
- `botToken` ref cleared to `''` immediately on successful connect
- No `console.error(e)` that could leak token via axios error object
- Backend never returns token in GET response

**Error handling**:
- 409 → "This bot is already bound to agent '{name}'" (surfaces agent name from backend)
- 400 → Invalid token format or failed getMe validation
- 502 → Telegram API unreachable
- Generic fallback for unexpected errors

### Integration: `src/frontend/src/components/agent-settings/channels/MessagingRows.vue`

TelegramChannelPanel is imported and rendered between the Slack and Public Links sections:

```vue
<SlackChannelPanel :agent-name="agentName" />
<div class="border-t ..."></div>
<TelegramChannelPanel :agent-name="agentName" />
<div class="border-t ..."></div>
<PublicLinksPanel :agent-name="agentName" />
```

## Group Chat Support (TGRAM-GROUP)

### Overview

Agents can participate in Telegram group chats. Bots respond to @mentions and direct replies in groups. Per-group configuration controls trigger mode and welcome messages. Added 2026-04-11.

### Group Message Flow

```
Telegram Group Chat
    |
    v (HTTP POST — message update)
TelegramWebhookTransport.handle_webhook()
    |
    v (inject _bot_id, _bot_username, _agent_name)
TelegramWebhookTransport._process_update()
    |  - Member events (my_chat_member, chat_member) → adapter.handle_member_event()
    |  - Commands with @botname suffix → adapter.handle_command()
    |  - Regular messages → on_event(update)
    v
TelegramAdapter.parse_message(update)
    |  - Detect group vs private (chat.type in {"group", "supergroup"})
    |  - Check @mention in entities → _is_bot_mentioned()
    |  - Check reply_to_message → _is_reply_to_bot()
    |  - A /command@botname also counts as tagged (ent#600)
    |  - If neither and trigger_mode not in {"all", "observe"} → metadata.observe_only=True (ent#600;
    |    previously return None). Every untagged group message carries metadata.untagged=True.
    |  - Groups only: sender_display_name / sender_username (attributed history, #903) and
    |    topic_id for forum supergroups
    |  - Strip @mention from text for cleaner agent input
    v
ChannelMessageRouter.handle_message()
    |  - Rate limit with per-group key (telegram:{bot_id}:group:{chat_id})
    |  - Silent drop on rate limit (no public error message in group)
    |  - Add sender identity context (Issue #349): "[Group: {title}]\n[From: @{username} ({first_name})]"
    |  - Step 0 (ent#600): observe_only → _record_observed_message() — persist the message into the
    |    GROUP session with its speaker label, note last_untagged_seen_at, prune on cadence; return.
    |    No rate-limit charge, no typing, no reaction, no execution. Bare /commands are skipped.
    |  - Session key is per CHAT ({bot_id}:group:{chat_id}[:topic:{thread}]) — ent#600; DMs stay per user
    |  - Context = sender identity (+ [Replying to X: "…"] quote) + bounded attributed history block
    |    from the group session (newest 40 within 24h, [NO_REPLY] rows skipped, lines clamped) + text.
    |    Per-group `context_enabled` off ⇒ the fresh prompt AND nothing recorded (no user row at
    |    step 7, no rows at step 11, no observed rows, no broadcasts). DM history can never appear:
    |    a DM session carries a different key.
    |  - The tagged user turn is persisted BEFORE execution (stored order = what the group saw);
    |    every group write prunes the session to 500 rows each time its count crosses a multiple of 50
    |  - Execute via TaskExecutionService
    v
Response Check (Issue #349 — observe mode):
    |  - If response contains "[NO_REPLY]" → skip sending, return silently
    v
TelegramAdapter.send_response()
    |  - Reply to triggering message via reply_parameters (threaded in group)
    v
User sees response as reply in group
```

### Sender Identity (Issue #349)

In group chats, the agent previously couldn't identify who sent messages. The router now prepends sender context:

```
[Group: My Community Chat]
[From: @johndoe (John)]

Hey, what time does the meeting start?
```

**Implementation**: `ChannelMessageRouter._format_group_sender()` in `src/backend/adapters/message_router.py` extracts:
- `chat_title` from message metadata
- `username` from message metadata (if available)
- `first_name` from `raw_message.from` (fallback to `User #{sender_id}`)

This enables the agent to:
- Address users by name in responses
- Track who asked what in multi-user conversations
- Implement user-specific behavior if needed

### Trigger Rules

| Condition | trigger_mode=mention | trigger_mode=all | trigger_mode=observe |
|-----------|---------------------|-----------------|---------------------|
| @mention in entities or caption entities (ent#934) | ✅ Process | ✅ Process | ✅ Process |
| Reply to bot's message | ✅ Process | ✅ Process | ✅ Process |
| Regular message (no mention) | 👁 Observe — recorded as group context, no turn (ent#600; was ❌ Skip) | ✅ Process | ✅ Process (agent may skip reply) |
| `/command@botname` | ✅ Process (counts as tagged, ent#600) | ✅ Process | ✅ Process |
| Bare `/command` (no suffix) | ❌ Skip — neither executed nor recorded | ✅ Process | ✅ Process |

**Observation Mode (Issue #349)**: In `observe` mode, the agent sees all messages (like `all` mode) but can return `[NO_REPLY]` anywhere in its response to suppress sending. This enables selective engagement — the agent monitors conversation context and chooses when to participate.

### Group Conversation Context (ent#600, TGRAM-GROUP-CTX)

The trigger rules above decide when the agent *speaks*; this decides what it *knows* when it does. Every trigger mode gets the same context; what `mention` mode adds is the **observe** path — seeing without spending a turn (the thing `observe` mode could only do at one agent run per message).

**Store** — the group's own `public_chat_sessions` row, keyed per chat by `TelegramAdapter.get_session_identifier` (`{bot_id}:group:{chat_id}`, plus `:topic:{message_thread_id}` in forum supergroups). Before ent#600 the key was per *sender* even in a group, which is why group turns ran with fresh context (#1649 pinned that as a known limitation and asked for this re-decision). DMs keep `{bot_id}:{sender}:{chat}`, so DM history structurally cannot reach a group reply — the reason for the old fresh-context rule still holds. MEM-001 memory stays excluded for groups (router: `verified_email and not is_group`), so a shared session cannot feed one user's durable memory (learnings 2026-07-04).

**Observe path** (`ChannelMessageRouter._record_observed_message`, step 0): for `metadata.observe_only` messages — resolve the agent (auto-creates the group config), `adapter.note_untagged_seen` (stamps `last_untagged_seen_at`), then record only if `adapter.group_context_enabled` and, under `group_auth_mode=any_verified`, the group is unlocked. Persists `role=user` with `sender_label` (#903), prunes the session to `STORE_CAP` (500) rows each time its count crosses a `PRUNE_EVERY` (50) boundary (`_prune_group_session_if_due`, shared with the tagged-turn path so `all`/`observe` groups are bounded too). Never raises. Bare `/commands` are skipped; the transport also refuses to *execute* them (`_process_update` gates the command branch on `observe_only`) — otherwise `/reset` from any member would have started firing un-tagged the moment parse_message stopped returning None.

**Turn context** (router step 7, groups): `_format_group_sender` (identity + `reply_quote_line` — the zero-config slice that works with Privacy Mode on) + `_group_history_block` + the text. The block is rendered by `services/telegram_group_context.format_group_history`: newest `MAX_MESSAGES` (40, env `TELEGRAM_GROUP_CONTEXT_MAX_MESSAGES`) within `MAX_AGE_HOURS` (24, env `TELEGRAM_GROUP_CONTEXT_MAX_AGE_HOURS`), `[NO_REPLY]` assistant rows dropped (over-fetched 2× so they don't eat the window), each line collapsed to one line and clamped to 500 chars, labels clamped/de-bracketed, assistant lines prefixed `[agent]`, the two delimiters defanged in content — every copy's leading `[` becomes `(`, ignoring case, in one pass (`utils/untrusted_text.defang_bracket_markers`; deleting them with a single `replace` reassembled a nested copy, trinity-enterprise#419). Observed history is untrusted third-party input — every member can put text in front of the agent without addressing it. The tagged user turn is persisted at step 7 (before execution) and step 11 skips it (`_user_turn_persisted`), so a message posted during a long run sorts after the one it answers, and a failed run keeps the tagged message in memory. The block never replays a gated request (trinity#3402): an observed or tagged message that invokes a skill gated on the agent is stored with `gate_hold = named` (a channel sender never self-approves), a turn the gate held or refused marks its step-7 row with the verdict (`_mark_gate_hold`, which also covers a hold the reply quote caused), and `get_recent_public_chat_messages` leaves marked rows out — see [skill-gate.md](skill-gate.md).

**Status** (`group_context_status`, surfaced as `context_status`/`context_hint` on `GET …/telegram/groups` and in `TelegramChannelPanel.vue`): `off` (toggle) → `all_messages` (`last_untagged_seen_at` set — evidence wins; an admin bot receives everything regardless of Privacy Mode) → `tagged_only` (`getMe.can_read_all_group_messages` = 0; hint: `/setprivacy` → Disable, remove & re-add the bot, or make it admin) → `unconfirmed` (flag 1 or unknown, nothing seen yet; hint: re-add / press Verify). The flag is stored on `telegram_bindings.can_read_all_group_messages` at connect, at Verify (`POST …/telegram/test` without chat_id), and when the bot is added to a group (`_handle_bot_member_change` → `fetch_can_read_all_group_messages`, best-effort after the config write).

**Side-effects of the per-chat key**: `/reset@bot` by any member clears the group's shared context (documented; a bare `/reset` is inert in mention mode); proactive `send_group_message` broadcasts (#1649) now land in the session a reply reads; ent#265 completion reports still are not written into group context.

Guards: `tests/unit/test_ent600_telegram_group_context.py`; the #1649 tripwire (`test_1649_group_message_history.py`) now asserts the keys coincide.

### Member Events

**`my_chat_member`** — Bot's own status changes (no admin required):
- Bot added to group (`left/kicked → member/administrator`) → `get_or_create_group_config()` with auto-activate
- Bot removed from group (`member/administrator → left/kicked`) → `deactivate_group_config()`

**`chat_member`** — Other users' status changes (requires bot admin):
- User joins group → send welcome message if `welcome_enabled` and `welcome_text` set
- Welcome text supports `{name}` placeholder for user's first name

### Database: `telegram_group_configs`

| Column | Type | Notes |
|--------|------|-------|
| id | INTEGER PK | Auto-increment |
| binding_id | INTEGER FK | References `telegram_bindings(id)` |
| chat_id | TEXT | Telegram chat ID (negative for groups) |
| chat_title | TEXT | Group name (updated on each interaction) |
| chat_type | TEXT | `"group"` or `"supergroup"` |
| trigger_mode | TEXT | `"mention"` (default) or `"all"` |
| welcome_enabled | INTEGER | 0 or 1 |
| welcome_text | TEXT | Welcome message template |
| is_active | INTEGER | 1=active, 0=deactivated (bot removed) |
| verified_by_email | TEXT | Email that verified this group (group_auth_mode support) |
| verified_at | TEXT | ISO timestamp when group was verified |
| created_at | TEXT | ISO timestamp |
| updated_at | TEXT | ISO timestamp |
| last_untagged_seen_at | TEXT | ent#600 — when an un-tagged message last reached the bot here (proof it sees the conversation) |
| context_enabled | INTEGER | ent#600 — per-group context opt-out; DEFAULT 1 |

(`telegram_bindings.can_read_all_group_messages INTEGER` — ent#600, Telegram's `getMe` fact; NULL = never checked.)

Unique constraint: `(binding_id, chat_id)`

### Group Config API

All endpoints require JWT + `OwnedAgentByName` (agent owner only):

- `GET /api/agents/{name}/telegram/groups` — List active group configs
- `PUT /api/agents/{name}/telegram/groups/{id}` — Update trigger_mode, welcome_enabled, welcome_text, allow_proactive, context_enabled (ownership verified; the two consent arms are human-only). Items carry `context_status` + `context_hint` (ent#600)
- `DELETE /api/agents/{name}/telegram/groups/{id}` — Deactivate group config (a person only: `Depends(require_person)`, trinity-enterprise#719)

### Frontend: Group Config UI

The `TelegramChannelPanel.vue` component shows group configurations when the bot is connected:

- Group list with chat title and type badge
- Trigger mode radio buttons (mention-only / all messages)
- Welcome message toggle with text input (`{name}` placeholder)
- Remove button per group (deactivates, doesn't delete)
- Context status badge + hint per group (`BaseBadge`: Sees all messages / Tagged messages only / Not confirmed yet / Context off — ent#600) and a **Group context** toggle (`BaseToggle`, `context_enabled`; switching it off also deletes the group's recorded history via `channel_history.purge_telegram_group_history`); Verify reloads the groups so a Privacy Mode change shows in place

### Group Authentication Mode (group_auth_mode)

When `group_auth_mode: "any_verified"` is set on the agent's access policy, groups require at least one verified member before the bot responds to anyone:

**Flow:**
1. Unverified user @mentions the bot in a group
2. Router checks `db.is_telegram_group_verified(binding_id, chat_id)`
3. Group not verified → `adapter.prompt_group_auth()` sends: "🔒 This agent requires at least one verified member in the group. Send `/login your@email.com` to verify..."
4. A user who verified via DM (@mentions the bot)
5. Router sees user's `verified_email` → calls `adapter.set_group_verified(message, agent_name, email)`
6. `telegram_group_configs.verified_by_email` is set → group unlocked
7. All future messages from any group member proceed normally

**New adapter methods** (`src/backend/adapters/telegram_adapter.py`):
- `is_group_verified(message, agent_name)` → checks `db.is_telegram_group_verified()`
- `set_group_verified(message, agent_name, email)` → calls `db.set_telegram_group_verified()`
- `prompt_group_auth(message, agent_name, bot_token)` → sends Telegram-native HTML prompt

**New DB methods** (`src/backend/db/telegram_channels.py`):
- `is_group_verified(binding_id, chat_id) -> bool`
- `get_group_verified_email(binding_id, chat_id) -> str | None`
- `set_group_verified(binding_id, chat_id, email)`
- `clear_group_verification(binding_id, chat_id)`

### Proactive Group Messaging (Issue #349)

Agents can send messages to groups without being triggered by a user message. Use cases include scheduled announcements, alerts, and status updates.

**API Endpoint** (`src/backend/routers/telegram.py`):
```
POST /api/agents/{agent_name}/telegram/groups/{chat_id}/messages
Body: { "message": "Hello group!" }
```

**Rate Limiting**:
- Per-group: 10 messages/hour/group
- Per-agent: 100 messages/hour total across all groups
- In-memory rate limit buckets cleared on backend restart

**Response**:
```json
{
  "ok": true,
  "chat_id": "-100123456",
  "group_title": "My Community",
  "message_id": 12345
}
```

**Session history (#1649)** — on confirmed delivery the broadcast is appended to a
channel session via `services/channel_history.py`, with `#903` shared-thread
attribution (role `assistant`, `sender_label` = agent, **`sender_email=None`** so a
broadcast is never folded into one participant's MEM-001 memory). Persisted only on
success — a failed send writes no phantom turn — and fail-soft, since the message is
already delivered by then.

> **Known limitation — the agent still does not RECALL its own group broadcast.**
> A Telegram group session is keyed per *(sender, chat)* (`get_session_identifier`
> has no group branch), and a broadcast has no human sender. It is therefore filed
> under a **synthetic agent-sender key** (`{bot_id}:{agent}:{chat_id}`) that nothing
> else writes to — so no participant's inbound session contains it, and a reply in
> the group won't carry it into context. This is deliberate: it makes the message
> recorded, auditable, and attributable without changing existing group-session
> behaviour. Real recall needs a per-chat group session, which is a behaviour change
> for every existing inbound group conversation — a separate decision, not this fix.
> Contrast Slack channels (thread-scoped), where the broadcast IS filed at the ts an
> in-thread reply resolves to, so recall works. `tests/unit/test_1649_group_message_history.py`
> pins this asymmetry so neither half drifts unnoticed.

**MCP Tools** (`src/mcp-server/src/tools/channels.ts`):

| Tool | Description |
|------|-------------|
| `list_channel_groups` | List Telegram groups the agent is connected to. Returns chat_id, title, type, trigger_mode. |
| `send_group_message` | Send a proactive message to a group. Supports Telegram HTML formatting. Max 4096 chars. |

**Agent Usage Example**:
```
# List available groups
list_channel_groups(channel_type="telegram")

# Send announcement
send_group_message(
    channel_type="telegram",
    chat_id="-100123456",
    message="<b>Update</b>: New features deployed!"
)
```

### Security Notes

- **No new attack surface**: Group messages use the same webhook endpoint with the same dual-layer auth
- **IDOR prevention**: Group config update verifies the config ID belongs to the requesting agent's binding
- **Context bleed prevention**: a group turn reads only the group's own per-chat session (ent#600; before that, fresh context) — a DM session carries a different key, so agent replies in a public group cannot leak prior DM conversation context. Observed group history is untrusted input and is rendered inside a delimited, clamped block (see Group Conversation Context)
- **Bot loop prevention**: Inherited from DM support — `parse_message()` skips messages from bots (`is_bot` check)
- **Silent rate limiting**: Rate limit errors are not sent to groups (would be visible to all members)
- **Membership not verified per message**: Telegram doesn't provide a cheap per-message membership check; this is standard bot behavior and is documented
- **Group verification persists**: Once a group is verified, `verified_by_email` is stored permanently; clearing requires admin action or bot removal

### Known Limitations

- **"All messages" trigger mode requires BotFather privacy mode change**: By default, Telegram privacy mode is ON and bots only receive @mentions/replies. The "all messages" mode works if the bot admin disables privacy mode via BotFather (`/setprivacy` → Disable). This is a manual step not automatable via the Bot API.
- **`chat_member` events require bot admin**: Welcome messages for user joins only work if the bot has admin rights in the group AND `chat_member` is in `allowed_updates`. If the bot isn't admin, events simply don't arrive — graceful degradation.
- **No `edited_message` handling**: Edited messages in groups are not processed. In mention-only mode this is rare.

## Access Control & `/login` Email Verification (#311)

Part of the unified cross-channel access control primitive. Full design (policy columns on `agent_ownership`, router gate logic, access-request inbox, Slack/public parity) lives in [unified-channel-access-control.md](unified-channel-access-control.md) — this section documents the Telegram-specific pieces only.

### Schema additions

Migration `access_control` adds two columns to `telegram_chat_links`:

| Column | Type | Notes |
|--------|------|-------|
| verified_email | TEXT | The email bound to this Telegram user within this bot, or NULL if unverified |
| verified_at | TEXT | ISO timestamp set when `set_verified_email` runs |

The unique index remains `UNIQUE(binding_id, telegram_user_id)`.

### New DB methods (`src/backend/db/telegram_channels.py`)

Added to `TelegramChannelOperations`:

- `get_chat_link(binding_id, telegram_user_id)` — lookup without auto-create (`record_inbound()` upserts and counts, which is wrong for a pure "is this user verified?" read)
- `get_verified_email(binding_id, telegram_user_id) -> str | None`
- `set_verified_email(binding_id, telegram_user_id, email)` — `INSERT OR IGNORE` to ensure the row exists, then `UPDATE` to set `verified_email` + `verified_at`
- `clear_verified_email(binding_id, telegram_user_id)` — nulls both columns

Exposed on the `Database` facade (`src/backend/database.py`):
- `db.get_telegram_verified_email(...)`
- `db.set_telegram_verified_email(...)`
- `db.clear_telegram_verified_email(...)`

### Adapter additions (`src/backend/adapters/telegram_adapter.py`)

**`async resolve_verified_email(message) -> str | None`**
Reads `db.get_telegram_verified_email(binding_id, telegram_user_id)` from the normalized message metadata. Used by the router gate before dispatching to an agent.

**`async prompt_auth(message, agent_name, bot_token=None)`**
Sends a Telegram-native HTML prompt instructing the user to verify with `/login your@email.com`. Called by the router gate when `require_email=True` and no verified email is bound.

**`handle_command` — new commands**

| Command | Behavior |
|---------|----------|
| `/login` (no args) | Sends usage instructions |
| `/login <email>` | `db.create_login_code(email, 10)` → `EmailService.send_verification_code(email, code)` → stores `_PENDING_LOGINS[(binding_id, telegram_user_id)] = email` → replies "📧 Sent a 6-digit code" |
| `/login <6-digit-code>` | Looks up pending email → `db.verify_login_code(email, code)` → on success `db.set_telegram_verified_email(binding_id, telegram_user_id, email)` + `_PENDING_LOGINS.pop(...)` → replies "✅ Verified" |
| `/logout` | `db.clear_telegram_verified_email(...)` + `_PENDING_LOGINS.pop(...)` |
| `/whoami` | Displays current verified email (or "not verified") |

**`_PENDING_LOGINS`** is a module-level in-memory `dict[(binding_id, telegram_user_id) -> email]`. Login codes have a 10-minute TTL in `email_login_codes` (same table used by email authentication), so a backend restart mid-verification simply forces the user to re-issue `/login <email>` — no migration required, no persistent state to corrupt.

### Router gate integration

The unified gate lives in `adapters/message_router.py` at step 5b of `_handle_message_inner` (see [unified-channel-access-control.md](unified-channel-access-control.md) for the full policy matrix). For Telegram:

- **1:1 DMs**: Gate calls `adapter.resolve_verified_email(message)` before step 9 (execution). If `None` and policy `require_email=True`, it invokes `adapter.prompt_auth(...)` and short-circuits — the message is not sent to the agent.
- **Group chats**: The gate is **bypassed** for group messages. Groups are gated by bot membership (the group admin who added the bot is trusted), not per-user email verification. Trying to verify every group member via DM would be a poor UX and, for large groups, impractical.

### `/login` state machine (DM)

```
stranger sends "hi"
    |
    v
router step 5b: resolve_verified_email() → None
    |
    v
policy.require_email=True → adapter.prompt_auth()
    |
    v
user sends "/login user@example.com"
    |
    v
handle_command:
    db.create_login_code(email, ttl=10min)
    EmailService.send_verification_code(email, code)
    _PENDING_LOGINS[(binding_id, user_id)] = email
    reply: "📧 Sent a 6-digit code to user@example.com"
    |
    v
user sends "/login 123456"
    |
    v
handle_command:
    email = _PENDING_LOGINS[(binding_id, user_id)]
    check_login_rate_limit_account_only(email)   ← the address's sign-in budget, shared
        with the web sign-in (abilityai/trinity-enterprise#1625); spent →
        "Too many attempts. Try again in a few minutes." even for the right code
    db.verify_login_code(email, "123456") → OK
        (a wrong code, or one the login policy refuses, is charged to that budget;
        record_login_attempt_account_only(email, success=True) clears it)
    db.set_telegram_verified_email(binding_id, user_id, email)
    _PENDING_LOGINS.pop(...)
    reply: "✅ Verified as user@example.com"
    |
    v
user sends "what's the weather?"
    |
    v
router step 5b: resolve_verified_email() → "user@example.com"
    |
    v
gate admits (or issues access-request, per policy) → agent executes
```

### Transport

No changes to `src/backend/adapters/transports/telegram_webhook.py`. The transport already dispatches `/`-prefixed messages to `adapter.handle_command` before the router pipeline, so `/login`, `/logout`, and `/whoami` are picked up for free.

## File Upload Support (#354 Phase 1, #487 Phase 2)

Phases 1 and 2 of issue #354 deliver Telegram file upload end-to-end:
Phase 1 (#355) shipped extraction, download, magic-byte MIME validation,
size checks, and audit logging; Phase 2 (#487) wired the validated bytes
into the agent workspace, hardened filename sanitization, and added
explicit user-facing failure handling.

### File Types Supported

| Type | Telegram Field | Extraction Notes |
|------|----------------|------------------|
| Photos | `message.photo` | Array of sizes; extracts largest (last) as `photo.jpg` |
| Documents | `message.document` | Preserves `file_name`, `mime_type` from Telegram |

Voice messages are handled via Gemini transcription (#318). Video, video
notes, and stickers are not yet supported.

### Adapter Changes (`src/backend/adapters/telegram_adapter.py`)

**`_extract_files(message: dict) -> list[FileAttachment]`** (static method)

Parses Telegram message dict and returns `FileAttachment` objects:
- Photos: Takes `photo[-1]` (largest size), sets `mimetype="image/jpeg"`, `name="photo.jpg"`
- Documents: Uses `file_name`, `mime_type`, `file_size` from Telegram

**`async download_file(file: FileAttachment, message: NormalizedMessage) -> bytes | None`**

Two-step Telegram Bot API download:
1. `POST getFile` with `file_id` → returns `file_path`
2. `GET /file/bot{token}/{file_path}` → returns raw bytes

Returns `None` on any failure (missing agent_name, API error, download error).

**`parse_message()` changes**

- Calls `_extract_files()` and populates `NormalizedMessage.files`
- File-only messages (no text, no caption) now accepted with placeholder text `"[File: {filename}]"`

### Message Router Changes (`src/backend/adapters/message_router.py`)

**Post-download security validations:**

1. **Size validation (TOCTOU defense)**: After download, re-checks `len(content) <= MAX_FILE_SIZE` — Telegram's `file_size` is advisory; actual content is authoritative.

2. **Magic-byte MIME validation**: If `python-magic` is available, validates actual content type matches claimed MIME. Logs warning on mismatch but does not reject (graceful degradation).

3. **Audit logging**: Successful file uploads logged via `platform_audit_service.log_event()` with `event_type="file_upload"`.

**`_MAGIC_AVAILABLE` flag**: Set at module load based on `python-magic` import success. Missing library logs warning once, disables magic validation.

### Infrastructure Changes

**`docker/backend/Dockerfile`**:
- Added `libmagic1` to apt-get (runtime dependency for python-magic)
- Added `python-magic==0.4.27` to pip install

### Data Flow

```
User sends photo/document in Telegram
    |
    v
TelegramAdapter.parse_message()
    |- _extract_files() → [FileAttachment]
    |- Build NormalizedMessage with files field
    v
ChannelMessageRouter.handle_message()
    |- Resolve verified_email via adapter.resolve_verified_email()
    |- _handle_file_uploads(verified_email=...):
    |     |- adapter.download_file(file, message)
    |     |- Size validation (TOCTOU)
    |     |- Magic-byte MIME validation (if available)
    |     |- sanitize_filename: NFKC + basename + safe-char regex +
    |     |    200-char truncation + collision dedup (-1, -2, …) +
    |     |    path policy (some names -> <stem>-upload.<ext>)
    |     |- container_put_archive → /home/developer/uploads/{session}/{name}
    |     |- Audit log (includes uploader and dest_path)
    |     |- Inject "[File uploaded by {uploader}]: {name} ({size}) saved to {path}"
    |- If all writes failed: reply "Sorry, I couldn't save the file(s)…"
    |    and skip agent execution (Issue #487 AC6)
    v
Agent prompt includes file-upload notice → agent reads file with Read tool
    |
    v (after execution completes)
_cleanup_uploads removes per-session directory
```

### Phase 2 Delivery Details (#487)

The shared, channel-agnostic `_handle_file_uploads` method in
`src/backend/adapters/message_router.py` does the actual workspace
delivery. Telegram inbound files use the same code path as Slack inbound
files (#222).

**Storage layout**: per-session directory at
`/home/developer/uploads/{sanitized_session_id}/`. Files live only for
the duration of the agent execution and are removed by `_cleanup_uploads`
once the response is sent. This prevents cross-user contamination on
shared agents and keeps the workspace clean between turns. If users need
file persistence across conversations, they re-upload the file (matches
the Slack pattern).

**Filename sanitization** (`sanitize_filename` in `services/upload_service.py`):
1. **NFKC unicode normalize** — collapses fullwidth/halfwidth and
   combining sequences so unicode-encoded path-traversal attempts (e.g.
   fullwidth `．．／`) cannot survive `os.path.basename`.
2. **`os.path.basename`** — strips any leading directory components.
3. **Safe-char regex** — replaces anything outside `\w.\-()` with `_`.
4. **Empty/dot-only fallback** — defaults to `file_{file_id}`, the id reduced to the same safe characters.
5. **200-char truncation** — preserves the extension when possible
   (`stem[:keep].ext`) so file type stays detectable.
6. **Collision dedup** — appends `-1`, `-2`, … before the extension when
   the sanitized name is already in the per-message set. Each
   `_handle_file_uploads` call gets a fresh `used_names` set.
7. **Path policy** — `upload_name` asks `file_path_policy.decide(SHARE, WRITE, …)` about the
   final name in the session folder; some names are saved as `<stem>-upload.<ext>`, and when
   no name is allowed the file is not saved and the agent is told.

**Chat injection format** (every channel, not just Telegram):
- Successful file: `[File uploaded by {uploader}]: {filename} ({size}) saved to {dest_path}`
- Successful image: `[File uploaded by {uploader}]: {filename} ({size}) — image provided for visual analysis` (image delivered as vision content block — see #562)
- Workspace write failure: `[File upload failed]: {filename} — {reason}`

`{uploader}` is the verified email when `adapter.resolve_verified_email`
returned one (Issue #311), otherwise `adapter.get_source_identifier(message)`
(e.g. `telegram:{bot_id}:{user_id}`). The prefix gives the agent
human-readable provenance for any file in its workspace.

**Failure modes**:
- *Validation rejection* (unsupported MIME, size limit, MIME mismatch,
  download error): logged in description block; agent runs and can
  explain the rejection to the user. Does not count as a "write
  attempt" so it never triggers the all-failed abort.
- *Workspace write failure* (mkdir error, `container_put_archive` returns
  False, tar pack exception): logged in description with `[File upload
  failed]:` prefix.
- *All writes failed* (every file that reached the write stage failed):
  router replies "Sorry, I couldn't save the file(s) you sent. Please
  try again in a moment." on the channel, runs cleanup, and returns
  before agent execution. The agent never sees a half-broken upload
  context.
- *Partial failure* (some succeeded, some failed): agent runs with
  mixed descriptions, can choose how to respond.

**Audit log entries** (`platform_audit_service.log` with
`event_type=EXECUTION`, `event_action="file_upload"`) include the final
`dest_path`, `storage` (`container_file` or `inline_base64`), and
`uploader` so the audit trail captures who uploaded what to which agent.

### Phase 3: Vision Delivery via stream-json (#562)

**Problem**: Images embedded as `data:` URIs in the text prompt were opaque strings — the Claude Code CLI never forwarded them to the Claude API as real image content blocks, so agents could not see the images.

**Fix**: `_handle_file_uploads()` now returns image MIME/base64 dicts as a 4th element of its tuple (`image_data: list`). For image MIME types, the file is still written to the container workspace (read tool fallback), but it is also collected for vision delivery. The description changes from `"image attached inline"` to `"image provided for visual analysis"` (no `data:` URI appended).

`message_router.py` passes `images=image_data or None` into `task_execution_service.execute_task()`. The service adds it to the `/api/task` HTTP payload. The agent-side `chat.py` router passes it to `runtime.execute_headless()`. In `claude_code.py`, when `images` is truthy, two changes take effect:

1. `--input-format stream-json` is appended to the `claude` CLI command.
2. `stdin` payload is a JSON message instead of plain text:
   ```json
   {"type": "user", "message": {"role": "user", "content": [
     {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "<b64>"}},
     {"type": "text", "text": "<prompt>"}
   ]}}
   ```

The `GeminiRuntime` and `AgentRuntime` ABC gained an `images` parameter (ignored by Gemini today) to prevent `TypeError` on any image task.

**Stdin write ordering**: stdout/stderr reader threads are started before `process.stdin.write()` to prevent pipe deadlock when the image payload is large. The write itself runs inside the executor thread (not the async event loop) to avoid blocking.

**Key files**:
- `src/backend/adapters/message_router.py` — 4-tuple return, `images or None` passthrough
- `src/backend/services/task_execution_service.py` — `images` param, forwarded in payload
- `docker/base-image/agent_server/models.py` — `ParallelTaskRequest.images` field
- `docker/base-image/agent_server/routers/chat.py` — passes `images` to `execute_headless()`
- `docker/base-image/agent_server/services/claude_code.py` — stream-json stdin + flag
- `docker/base-image/agent_server/services/runtime_adapter.py` — ABC signature updated
- `docker/base-image/agent_server/services/gemini_runtime.py` — GeminiRuntime signature updated

### Tests

17 unit tests in `tests/unit/test_channel_image_vision.py` (#562):
- `TestParallelTaskRequestImages` (4 tests): model field defaults and acceptance
- `TestStreamJsonPayload` (6 tests): payload construction for 0/1/N images
- `TestCmdContainsInputFormat` (4 tests): `--input-format stream-json` added iff images present
- `TestHandleFileUploadsImageReturn` (3 tests): 4-tuple return, image vs non-image MIME

27 unit tests in `tests/unit/test_file_upload.py`:
- `TestTelegramFileExtraction` (4 tests): Photo/document extraction
- `TestTelegramFileDownload` (3 tests): Bot API two-step download
- `TestMessageRouterFileValidation` (2 tests): Size formatting, magic flag
- `TestParseMessageWithFiles` (2 tests): `parse_message` populates `files`
- **`TestFilenameSanitization` (11 tests, #487)**: path traversal (unix +
  unicode-encoded), absolute-path stripping, NFKC preservation, length
  truncation with/without extension, collision dedup with/without
  extension, empty/dot-only fallback, unsafe-char stripping
- **`TestFileDeliveryFormat` (2 tests, #487)**: injection includes
  verified email when present, falls back to `source_identifier`
- **`TestFileDeliveryFailures` (3 tests, #487)**: all-failed signals
  abort, partial failure proceeds with mixed descriptions, validation-
  only rejections do not signal abort

### Out of Scope

- Per-user namespaced folders (one shared per-session dir per agent)
- Storage quotas, retention, or cross-session persistence policies
- Virus scanning of uploaded bytes
- Voice/video/stickers (voice has its own Gemini path; rest unsupported)
- Slack-specific upload behavior changes (the shared code path applies
  uniformly; Slack inherits the Phase 2 hardening for free)
- Web chat file upload (#364, separate flow)

## In-Progress Status Indicator (ent#264)

While a Telegram-triggered execution runs (up to hours under TIMEOUT-001), the
user previously got zero feedback between sending a message and the reply.
Three fail-soft layers now cover the gap, default ON with a per-binding toggle:

1. **Immediate ack** — 👀 reaction on the triggering message
   (`setMessageReaction`), set at router step 8. Persistent, zero message noise.
2. **Typing garnish** — the pre-existing one-shot `sendChatAction typing`,
   preserved verbatim (fires on every turn, including observe-mode).
3. **Elapsed-time placeholder** — past a 30s threshold, a
   "⏳ Working on it — N min elapsed · updated HH:MM UTC" message is sent
   (`disable_notification: true`, explicit HTML parse mode) and edited in place
   every 60s, then resolved at every terminal (deleted; fallback edited to a
   neutral "✔ Done." / "⚠️ Finished with an error.").

### Channel-agnostic seam (Invariant #9)

The refresh driver is a **start/progress/resolve** seam — the router owns the
ticker; adapters implement a default-no-op hook. Slack/WhatsApp/VoIP declare no
threshold and behave byte-identically; ent#228 (Slack) later implements only
the hook, not the loop.

- `adapters/base.py` — `indicate_progress(message, elapsed_seconds)` default
  no-op + capability attrs `progress_threshold_seconds` (None ⇒ never armed) /
  `progress_interval_seconds`.
- `adapters/message_router.py` — `_arm_progress_driver` (after step 8's
  `indicate_processing`; both wrapped in try/except so a raising hook never
  aborts the turn), `_progress_loop` (elapsed origin captured BEFORE the
  threshold sleep; per-tick try/except), `_resolve_indicator` at all three
  terminals (failed/cancelled, exception, success in `_finalize_response` —
  BEFORE the `[NO_REPLY]` early-return), and an idempotent `try/finally`
  `_cancel_progress_driver` backstop.
- `adapters/telegram_adapter.py` — upgraded `indicate_processing` (single
  binding read → per-turn `_progress_cfg` stash, typing, 👀 reaction; whole
  body never raises), new `indicate_progress` / `indicate_done`, fail-soft
  primitives `_set_message_reaction` / `_edit_message_text` /
  `_delete_message` / `_send_placeholder_message` (mirror `_send_message`:
  one 429 retry honoring `retry_after` capped 30s; never log the
  token-bearing URL).

**Race closures (by construction):**
- *Tick-after-resolve*: `_resolve_indicator` cancels AND awaits the driver dead
  before `indicate_done` — no edit can land after the delete.
- *Resolve-vs-first-send*: the first placeholder send runs in its own shielded
  future (`_send_and_record_placeholder` — the `message_id` write lives INSIDE
  the shielded coroutine); the resolve path settles the in-flight future
  (bounded 10s) before `indicate_done`, so the id is recorded and the delete
  finds it — no stranded "working…".
- *Singleton concurrency*: ALL per-turn state rides
  `NormalizedMessage.metadata` (`_progress_cfg`, `_indicator_driver`,
  `_indicator_inflight`, `_indicator_placeholder_id`, `_indicator_degraded`,
  `progress_ack_eligible`) — the adapter instance holds nothing.

### Gating matrix

| Context | Reaction + placeholder | Typing |
|---|---|---|
| DM | ✅ (toggle ON) | ✅ |
| Group, @mention / reply-to-bot | ✅ (toggle ON) | ✅ |
| Group, `all` trigger mode, un-mentioned | ✅ (toggle ON — the bot replies to everything there; excluding it would recreate the zero-feedback problem) | ✅ |
| Group, `observe` mode, un-mentioned | ❌ (a visible reaction would reveal a silently-observing bot) | ✅ |
| Toggle OFF | ❌ | ✅ |

Eligibility is computed once in `parse_message` (where the trigger facts are in
hand) and stashed as `metadata["progress_ack_eligible"]`; toggle reads are
per-turn, so flipping mid-run takes effect on the NEXT turn.

### Toggle surface

- Column `telegram_bindings.progress_indicator_enabled INTEGER DEFAULT 1` —
  dual-track migration (SQLite `telegram_progress_indicator` + Alembic
  `0031_telegram_progress_indicator`); no backfill (DEFAULT 1 populates
  existing rows). Read predicate is Python-side `v is None or v != 0` (never
  SQL — `NULL != 0` is NULL there).
- `GET /api/agents/{name}/telegram` surfaces the flag — and was access-hardened
  in this change from bare `get_current_user` to `AuthorizedAgentByName`
  (the response embeds `webhook_url` ⊃ webhook secret). The sibling
  `GET .../telegram/groups` (group chat ids/titles — tenant data, read by the
  same panel flow) got the same accessor; the group-message POST was already
  owner-gated, so no usable flow narrows.
- `PUT /api/agents/{name}/telegram/progress-indicator` `{enabled}` —
  `Depends(require_person)` (a signed-in session or the person's own `user`
  key) + `OwnedAgentByName`, 404 without a binding; dedicated route so
  toggling never re-sends the bot token (mirrors `PUT /voip/enabled`).
- UI: switch in `TelegramChannelPanel.vue` (Slack `allow_proactive` precedent).

### Degradation ladder / Bot API constraints

1. Reaction fails (reactions disabled per-chat, permissions, old chat → 400) →
   swallowed; typing + placeholder still work. 👀 is in the allowed bot
   reaction set; ⚙️/✅ are NOT (the Slack ⏳→✅ pattern does not port) — the
   reaction is CLEARED at every terminal, no success-👍 swap.
2. Placeholder send/edit failures (incl. timeouts) count toward a per-turn
   degraded flag: 2 consecutive failures stop all further progress HTTP (a
   fleet-wide Telegram outage quiesces instead of retrying per-turn-per-minute).
3. Edit cadence 60s with one 429 retry honoring `retry_after` (cap 30s) —
   well under the ≈1 msg/s per-chat / ≈20 msg/min group budget.
4. Everything failing degrades to the pre-ent#264 typing-only behavior; the
   turn itself is NEVER failed by indicator code.

### Residuals & coupling

- **Backend restart mid-run** strands the 👀/placeholder (accepted, same class
  as Slack's stranded ⏳); the placeholder's `· updated HH:MM UTC` stamp makes
  it self-dating rather than an unresolvable lie.
- **Bounded in-flight settle**: the resolve path waits at most **10s** for an
  in-flight first placeholder send before proceeding to `indicate_done` — a
  first send slower than that (e.g. a 429 `retry_after` ≥ 10s on that exact
  send) is abandoned and can strand its placeholder (same accepted class;
  self-dating text applies). The terminal path is never blocked longer than
  the bound.
- **Inline-sync coupling** (for #1081/#1083 pickers): the driver assumes
  channel turns execute inline (`execute_task` awaited in `_run_agent_task`;
  channel triggers are NOT in `ASYNC_DISPATCH_ELIGIBLE_TRIGGERS`). If channel
  triggers ever move off the inline path, the in-process driver and
  metadata-borne state silently never resolve — the successor is the durable
  seam ent#265 rides (`source_channel*` columns + #1578 terminal events). The
  adapter-hook API survives that migration; only the router ticker moves.

### Testing

`tests/unit/test_ent264_telegram_progress_indicator.py` (61 tests, no
backend): primitive payload shapes + fail-soft, `indicate_processing`
gating/never-raises, placeholder lifecycle + degraded quiesce +
static-template-only egress (ent#224 class), `indicate_done` teardown +
fallbacks, singleton metadata isolation, router driver arm/tick/resolve
ordering at both terminal flavors, resolve-vs-first-send race, 429-backoff
cancel promptness, `[NO_REPLY]`-still-resolves, step-8 wrap regression guard,
live-select column test, real-DB facade round-trip, legacy-table SQLite
migration, renumber-safe Alembic-twin existence, GET JSON field pinning +
hardening pin, PUT guard matrix.
## Completion Report-Back (ent#265)

A **delegated or background** execution whose channel context was inherited
from a Telegram-triggered turn reports its terminal (✅/⚠️) back into the
originating chat, threaded to the triggering message — see
[channel-completion-report.md](channel-completion-report.md) for the full
mechanism (binding-agent identity, D0 inheritance persistence, chokepoints,
rendering). Telegram-side surface added here:

- **Column**: `telegram_group_configs.allow_proactive INTEGER DEFAULT 1` —
  per-group consent for completion reports (default ALLOW for existing and new
  groups; opt-out mute). DMs need no flag — a chat link is
  consent-by-construction.
- **Toggle**: per-group **"Completion reports"** toggle (`BaseToggle` since ent#600) in
  `TelegramChannelPanel.vue` (via the existing `updateGroup` PUT). The
  `allow_proactive` arm of `PUT /api/agents/{name}/telegram/groups/{id}` is
  human-only (`assert_person`, the PERSON allowlist); `trigger_mode`/welcome
  arms stay agent-callable.
- Inline turns (`triggered_by="telegram"`) NEVER report — the adapter already
  replied (the no-double-post rule).
- The proactive group-send endpoint is deliberately NOT gated on this flag
  (follow-up: coherence gate with ent#223's Slack shape).

## Turn Tier of a Verified Sender (abilityai/trinity-enterprise#1625)
A DM whose chat link holds a `/login`-verified address that matches an account with access to the agent is rated as that account (the owner or an admin `owner`, a shared person `(share, person, uid)`); a group message never is, the unlocking one included. Only while the link's `verified_at` is strictly under 30 days old (`config.CHAT_LINK_MATCH_MAX_AGE_DAYS`) and not before the account's `created_at`: `resolve_verified_email` reads the address and `verified_at` from one row (`db.get_telegram_chat_link`) and puts the time on the message for `door_match`; an older link, a missing or unreadable time, or an account created after the code is a visitor until a fresh `/login <code>` rewrites `verified_at`. Stated limit: an account that existed before the link and later binds its address (an email change with a code, setup binding the admin's address) is bounded only by the 30 days. `/login <code>` is charged to the address's sign-in budget (5 wrong codes in 15 minutes, the web sign-in's bucket, so wrong guesses here also lock that address's web sign-in for the window). See [Unified Channel Access Control](unified-channel-access-control.md#the-turn-is-rated-as-the-matched-account-abilityaitrinity-enterprise1625).

## Answering an Approval (abilityai/trinity-enterprise#1631)

`/approvals` and `/answer <code> <number> [note]` let a person who holds the deciding seat answer an agent's own approval in their private chat with the bot. The door trusts the person who holds the bot's credentials as it trusts the agent's owner, so it answers only an agent's own approvals and never a gate.

```
telegram_webhook._process_update            secret header (constant time), dedup, blocked sender
  └─ TelegramAdapter.handle_command → _approval_command (any case, @bot suffix)
       └─ channel_approval_service.handle    limit 20 / 10 min first; private chat; not forwarded
            ├─ adapter.resolve_verified_email
            └─ worker thread (anyio, so the sink's audit and wake reach the host loop)
                 ├─ message_router.matched_account_detail → turn_tier_service.door_match_detail
                 ├─ db.list_operator_queue_items(this agent, addressed to this person)
                 ├─ role_addressing.decides_detail       yes / no / None = could not check;
                 │    asked of ask_service.deciding_role_of(row): `approver` when the seated
                 │    approvers stand in for an empty primary seat
                 └─ ask_service.answer(compare_address=True, Actor.via="channel:telegram")
                      └─ respond_to_item: compare-and-set on pending + deadline + address,
                         writes answered_via in the same UPDATE
       └─ receipt email (EmailService), after the write, best effort
```

- **The code** is the first 8 base32 characters of an HMAC-SHA256 with `config.SECRET_KEY` over a label, the bot, the sender, the ask id and its title, question, proposed action and options. Nothing is stored. The key is the backend's own signing secret: it is in no agent's environment and no route returns it (`test_ent1631_channel_approval.py::TestTheCode`).
- **The card** is one message, never split. It carries a code only when `approver_run_service.plain_proposal`, `plain_option` and `printable` hold and it fits Telegram's limit; otherwise it says to open the approval in the Workspace. Bold labels are the platform's; the agent's text is escaped and quoted, one numbered label per part of the proposed action, so a line break cannot pass for another part. Letters that imitate bold labels get no code.
- **Refusals** are sentences in `channel_approval_service`; none writes anything. `None` from a seat, reach or account lookup is "try again".
- **A failure in the sink** is looked up before the reply: the row holds this person's answer (reported as recorded, receipt sent) or the reply says it could not confirm.
- **Elsewhere**: a command in a file's caption is answered "send it as text"; an untagged one in a mention-mode group is dropped and not kept as context (`_approval_command_elsewhere`).
- **The label**: `db/operator_queue.py::ANSWER_DOOR_LABELS` turns `answered_via` into `answered_through` ("Telegram"); the raw door name stays in the row and the audit log. Shown in the Operations page's Resolved list (`ResolvedCard.vue`, through `utils/operatorQueue.js::queueEndingBy`), in `/m` Recently ended (`queueEndingText`) and on the Workspace card (`workspaceOwnAnswer`).
- **Limits**: Telegram private chats only; the 30-day link; no message when an approval starts to wait; the approved action's result is not posted to the chat.

**Tests**: `tests/unit/test_ent1631_channel_approval.py` (real webhook, adapter, sink and rows), `src/frontend/tests/unit/answeredThrough1631.mount.spec.js`, `src/frontend/tests/unit/mobileAdminRecentlyEnded.spec.js`, `tests/unit/test_1402_prompt_contract.py` (the prompt's rule).

## Related Flows
- [channel-completion-report.md](channel-completion-report.md) — Delegated/background terminals report into the originating chat (ent#224/ent#265)
- [unified-channel-access-control.md](unified-channel-access-control.md) — Cross-channel access primitive (policy, router gate, access requests, group_auth_mode) (#311)
- [agent-sharing.md](agent-sharing.md) — Allow-list / ownership model the gate consults
- [email-authentication.md](email-authentication.md) — Shared `email_login_codes` infrastructure and `EmailService.send_verification_code`
- [slack-integration.md](slack-integration.md) — Slack equivalent (SLACK-001)
- [slack-channel-routing.md](slack-channel-routing.md) — Channel adapter abstraction (SLACK-002)
- [public-agent-links.md](public-agent-links.md) — Web-based public chat (shares session/execution infrastructure)
- [task-execution-service.md](task-execution-service.md) — Unified execution path (EXEC-024)

## Revision History

| Date | Changes |
|------|---------|
| 2026-04-11 | TGRAM-GROUP: Group chat support added. Trigger modes, welcome messages, member events. |
| 2026-04-12 | #311: `/login` email verification for DMs integrated with unified access control. |
| 2026-04-15 | Group authentication mode (`group_auth_mode: "any_verified"`). Groups can require at least one verified member. New columns `verified_by_email`/`verified_at` on `telegram_group_configs`. New adapter methods for group verification. |
| 2026-04-15 | #349: Phase 1-3 enhancements. Sender identity in group messages (`_format_group_sender`). Observation mode (`trigger_mode: "observe"`) with `[NO_REPLY]` marker. Proactive group messaging endpoint with rate limiting. MCP tools `list_channel_groups` and `send_group_message`. |
| 2026-04-16 | #354 Phase 1: Telegram file upload support. `_extract_files()` and `download_file()` in adapter. Post-download size/MIME validation in router. python-magic dependency. 11 unit tests. |
| 2026-04-18 | #318: Voice transcription via Gemini. `process_voice()` in telegram_media.py, voice processing hook in message_router.py. Limits: 5 min duration, 10MB size. 22 unit tests. |
| 2026-04-25 | #487 Phase 2: workspace delivery hardened. New `_sanitize_filename` helper (NFKC + basename + safe-chars + 200-char truncation + collision dedup). Chat injection format `[File uploaded by {uploader}]: {name} ({size}) saved to {path}`. All-writes-failed now replies via channel and aborts execution. Audit entries include `uploader`. 16 new tests (27 total in `test_file_upload.py`). |
| 2026-04-28 | #562: Vision delivery fixed. Replaced broken base64 data URI text embedding with proper `--input-format stream-json` vision content blocks delivered via Claude CLI stdin. `_handle_file_uploads` returns 4-tuple with `image_data`. `GeminiRuntime` and `AgentRuntime` ABC updated to accept `images` param. 17 new tests in `test_channel_image_vision.py`. |
| 2026-06-10 | #1130: Transcription model no longer hardcoded. Google retired `gemini-2.0-flash` (404 on every voice message); `_transcribe_audio_gemini` now uses `GEMINI_TRANSCRIPTION_MODEL` from config.py (default `gemini-3.5-flash`, env-overridable, #1076 empty-string-safe wiring in both compose files). Explicit retired-model log hint on 404. |
| 2026-07-31 | ent#264: In-progress status indicator — 👀 reaction ack + 30s-threshold elapsed-time placeholder via the new channel-agnostic start/progress/resolve seam (router-owned driver, `indicate_progress` hook). Default-ON per-binding toggle (`progress_indicator_enabled`, dual migration, dedicated human-only PUT); GET /telegram access-hardened to `AuthorizedAgentByName`. 61 unit tests. |
| 2026-07-31 | ent#265: Completion report-back — `telegram_group_configs.allow_proactive` (default allow), per-group "Completion reports" toggle, human-only PUT arm. Mechanism in [channel-completion-report.md](channel-completion-report.md). |
| 2026-12-23 | abilityai/trinity-enterprise#1631: `/approvals` and `/answer` — a seated person answers an agent's own approval from a verified private chat. The webhook's secret header is compared in constant time; a command may reply with several messages; `/help` lists every command. |

Long-reply validation: `test_3746_telegram_long_replies.py` covers inline code, Unicode/entity boundaries, bounded flood waits, HTML fallback, partial proactive delivery and token-free failure diagnostics. Request exceptions are not logged because their URLs may contain the bot token. Proactive `auto` delivery retains its existing fallback policy: after an unsuccessful Telegram attempt (including a confirmed prefix), it may send the full message through Slack or web within the same call. Only the successful channel receives the persisted outbound turn. This does not add durable per-chunk deduplication: a separate attempt or crash recovery retains the existing effect-level behavior.
