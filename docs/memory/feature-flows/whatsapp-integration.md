# WhatsApp Integration via Twilio (WHATSAPP-001)

**Issues**: #299 (Phase 1), #467 (Phase 2), #1315 (Phase 3 — outbound media), #1932 (inbound media fix)
**Status**: Phase 3 partial — outbound media attachments shipped (#1315) · inbound media download fixed (#1932)
**Extends**: SLACK-002 `ChannelAdapter` abstraction

Adds WhatsApp as a per-agent channel via Twilio's Programmable Messaging API.
Each agent owner brings their own Twilio AccountSid + AuthToken + from-number —
no platform-level Twilio account required.

## Scope

### In scope (Phase 1)
- One Twilio sender per agent (AccountSid + AuthToken + WhatsApp from-number)
- Inbound DMs → `WhatsAppAdapter` → `ChannelMessageRouter` → `TaskExecutionService`
- Outbound responses via Twilio REST (`POST /Messages.json`, HTTP Basic auth)
- Media in via Twilio-hosted URLs — SSRF-gated, two-tier (#1932). Any type is
  **fetched**; images reach vision blocks and text/CSV/JSON documents reach the workspace; PDFs require explicit `ALLOW_PDF_UPLOADS=true` (default false):
  `upload_service.UNSUPPORTED_MIMES` rejects `audio/`,
  `video/` and non-ZIP archives for **every** channel, so a voice note lands as
  `"<name> — unsupported format"`. That is the policy gate, not a download
  failure — and WhatsApp has **no** voice-transcription route
  (`message_router._maybe_transcribe_voice` returns early for
  `channel != "telegram"`)
- AuthToken encrypted at rest (AES-256-GCM via `CredentialEncryptionService`)
- Webhook HMAC-SHA1 verification via `twilio.request_validator.RequestValidator`
- Twilio Sandbox auto-detected from the well-known number `whatsapp:+14155238886`

### In scope (Phase 2 — #467, shipped 2026-04-23)
- `/login`, `/logout`, `/whoami` commands (dispatched by `twilio_webhook._process_update`)
- Redis-backed pending-login state with 10-minute TTL
  (keyed `whatsapp_pending_login:{binding_id}:{phone}`)
- Post-verification access gate inlined into `/login` so users learn their
  access status (shared / open_access / pending-approval) in the same message
- `access_requests.channel='whatsapp'` for restrictive-policy DMs
- `proactive_message_service._deliver_whatsapp()` — explicit-only channel
  (NOT part of `auto` fallback; see Phase 2 notes below)
- Markdown → WhatsApp-native syntax conversion in `send_response` so agent
  markdown (`**bold**`, `[text](url)`) renders correctly

### In scope (Phase 3 — #1315, outbound media, shipped)
- Outbound media attachments: `WhatsAppAdapter.send_response` delivers
  `ChannelResponse.files` as Twilio `MediaUrl` (one message per file), reusing
  FILES-001 storage to mint a public `?sig=` URL Twilio fetches server-side.
  Gated on `file_sharing_enabled`; text-link fallback when undeliverable as
  media. Each hosted file is addressed to the number the reply is going to, so
  it lists in no other client's Workspace Files tab. See *Flow: Outbound media
  attachments* below.

### Deferred
- **Phase 3 (remaining)** — SMS on the same Twilio binding, WhatsApp Business
  templates (for outbound-first messaging outside 24h window), interactive
  buttons, voice-note transcription, and promoting FILES-001 share URLs already
  present in `response.text` to `MediaUrl` (#1315 option b)
- **Out of scope** — WhatsApp group chats (Twilio's WhatsApp API does not
  support them)

## Entry Points

- **Backend router** (authenticated):
  - `GET /api/agents/{name}/whatsapp` — binding status
  - `PUT /api/agents/{name}/whatsapp` — configure credentials
  - `DELETE /api/agents/{name}/whatsapp` — remove binding
  - `POST /api/agents/{name}/whatsapp/test` — verify credentials / send test
- **Backend router** (public, HMAC-verified):
  - `POST /api/whatsapp/webhook/{webhook_secret}` — Twilio inbound webhook
- **Frontend**: Agent Detail → **Settings › Channels** → `WhatsAppChannelPanel.vue`

## Components

| Layer | File |
|-------|------|
| Adapter | `src/backend/adapters/whatsapp_adapter.py` |
| Transport | `src/backend/adapters/transports/twilio_webhook.py` |
| DB ops | `src/backend/db/whatsapp_channels.py` |
| DB facade methods | `src/backend/database.py` (WHATSAPP-001 section) |
| Schema migration | `src/backend/db/migrations.py::_migrate_whatsapp_bindings` |
| Router | `src/backend/routers/whatsapp.py` |
| Main wiring | `src/backend/main.py` (router includes + lifespan start/stop) |
| Settings back-fill | `src/backend/routers/settings.py` (piggybacks on `public_chat_url` save) |
| UI panel | `src/frontend/src/components/WhatsAppChannelPanel.vue` |
| UI mount | `src/frontend/src/components/SharingPanel.vue` |
| Outbound media (#1315) | `src/backend/services/agent_shared_files_service.py::create_share_from_bytes` (FILES-001 reuse) |
| New dependency | `twilio==9.10.5` (in `docker/backend/Dockerfile`) |

## Flow: Inbound WhatsApp message

```
WhatsApp user's phone
        │ (Meta's WhatsApp network)
        ▼
Twilio WhatsApp API
        │ POST form-encoded body
        │ X-Twilio-Signature: HMAC-SHA1(AuthToken, URL + sorted params)
        ▼
Cloudflare Tunnel (path-filtered: /api/whatsapp/webhook/*)
        │
        ▼
nginx (sets X-Forwarded-Proto $scheme)
        │
        ▼
uvicorn --proxy-headers (so request.url is https://...)
        │
        ▼
routers/whatsapp.py :: handle_twilio_webhook()
        │
        ▼
TwilioWebhookTransport.handle_webhook()
   1. Resolve binding by webhook_secret
   2. Decrypt AuthToken
   3. RequestValidator.validate()
   4. Dedup by MessageSid
   5. Inject _binding_id + _agent_name
   6. asyncio.create_task(process) — returns 200 empty TwiML
        │
        ▼
WhatsAppAdapter.parse_message() → NormalizedMessage
        │
        ▼
ChannelMessageRouter.handle_message() (unchanged)
        │  — rate limit
        │  — access control (#311 — uses resolve_verified_email()
        │     wired in Phase 2; unverified + require_email → prompt_auth)
        │  — session lookup
        │  — file downloads (via adapter.download_file with SSRF allowlist)
        │  — TaskExecutionService.execute_task()
        │
        ▼
WhatsAppAdapter.send_response()
        │
        ▼
Twilio REST: POST /2010-04-01/Accounts/{sid}/Messages.json
        │  (HTTP Basic AccountSid:AuthToken)
        ▼
WhatsApp user's phone
```

## Flow: `/login` command (Phase 2, #467)

```
WhatsApp user sends "/login user@example.com"
        │
        ▼
twilio_webhook._process_update
   — detects Body.startswith("/")
   — parses via WhatsAppAdapter.parse_message
   — if adapter.is_command(normalized):
        reply = await adapter.handle_command(normalized)
        adapter.send_response(channel_id, reply)    ← short-circuits the router
        return
        │
        ▼
WhatsAppAdapter._handle_login_command("/login user@example.com")
   1. Validate email shape (contains '@', no spaces, ≤254 chars)
   2. db.create_login_code(email, expiry_minutes=10)     ← shared with web/Telegram
   3. EmailService.send_verification_code(email, code)
   4. _set_pending_login(binding_id, wa_user_phone, email) — Redis SETEX 10min
   5. Return "📧 Sent a 6-digit code to `user@example.com`..."
        │
        ▼
WhatsApp user sends "/login 123456"
        │
        ▼
_handle_login_command("/login 123456")
   1. pending_email = _get_pending_login(binding_id, phone)  — Redis GET
   1b. check_login_rate_limit_account_only(pending_email)    — the address's
       sign-in budget, shared with the web sign-in (abilityai/trinity-enterprise#1625);
       spent → "Too many attempts. Try again in a few minutes." even for the right code
   2. db.verify_login_code(pending_email, "123456")          — crypto gate; a wrong
       code (or a policy refusal) is charged to the budget, a success clears it
   3. db.set_whatsapp_verified_email(binding_id, phone, email)
   4. _clear_pending_login(binding_id, phone)
   5. RUN ACCESS GATE INLINE:
       if email_has_agent_access OR policy.open_access:
           → "✅ Verified! You can chat normally."
       else:
           db.upsert_access_request(agent_name, email, "whatsapp")
           → "✅ Verified. 🔒 Access pending approval."
```

### Why inline the access gate?
Without it, a verified-but-not-shared user would see *"You can chat normally"*
at verification time, then hit *"Access pending approval"* on their first real
message. The inline check matches the Telegram pattern.

## Flow: Outbound markdown conversion

Agents emit standard markdown; WhatsApp uses its own syntax. `send_response`
runs `_markdown_to_whatsapp` before every Twilio POST so responses render
correctly. Conversions:

| Markdown | WhatsApp |
|----------|----------|
| `**bold**` / `__bold__` | `*bold*` |
| `*italic*` | unchanged (WA reads as bold — acceptable Phase 2 compromise) |
| `_italic_` | `_italic_` (passthrough) |
| `~~strike~~` | `~strike~` |
| ``` `code` ```  / ``` ```block``` ``` | passthrough |
| `# Header` / `## Sub` | `*Header*` |
| `[text](url)` | `text (url)` |

Implemented as a pure static method on `WhatsAppAdapter`; also exposed via
`format_response` for non-send callsites (e.g. proactive delivery).

**Linear by construction (abilityai/trinity-enterprise#1117).** The conversion
runs synchronously on the event loop over a reply with no length cap of its
own, so every rule is linear in the reply length. A header title must start and
end on a non-space. Link text may not contain brackets, and a URL may contain
anything except `)` and the `](` that starts the next link. The regexes run over
at most `_MARKDOWN_CONVERSION_MAX_CHARS` (4,000,000, sized to the result-callback
cap); text past it is appended unconverted, never dropped. Four inputs convert
differently from before:

- link text containing `[`: `[a [b](u)` becomes `[a b (u)`;
- a URL containing `](` stops at that point;
- a blank header (`#` and whitespace only) stays as written;
- a title starting with a non-ASCII space (NBSP, U+3000) keeps its `#` marks.

## Flow: Outbound media attachments (#1315)

Agents can attach files to a reply. `ChannelMessageRouter._extract_outbound_files`
already pulls large fenced code blocks (csv/json/etc., ≤500 KB each, ≤2 MB total,
≤5 files) out of the response text into `ChannelResponse.files` (`OutboundFile`,
bytes in memory). WhatsApp delivers them as Twilio `MediaUrl` attachments.

Twilio fetches a `MediaUrl` **server-side from the public internet** — it cannot
upload bytes the way Slack does. So each file is persisted to FILES-001 storage
and its public `?sig=` download URL is handed to Twilio.

That store is the same one the Workspace Files tab lists, so each file is
addressed to the number the reply is going to — and to the email the binding
verified for that number, if any — via
`turn_audience.whatsapp_recipient(binding_id, recipient)`
(trinity-enterprise#549); the hosted voice note
(`services/voice_reply_service.py::_deliver_whatsapp`) is addressed the same way.
An unverified number's media is in nobody's Files tab and shows on the owner's
Sharing panel under the number — the rule is in
[file-sharing-outbound.md](file-sharing-outbound.md) → *Who a file is for*.

```
WhatsAppAdapter.send_response(channel_id, response)
        │
        ▼
_prepare_outbound_media(agent_name, response.files,   ← per-file isolated
        recipient=channel_id, binding_id=binding.get("id"))   (keyword-only; omitted → the owner only)
   gate: db.get_file_sharing_enabled(agent_name)       (off → text-only + WARN)
   whatsapp_recipient(binding_id, recipient)           ← who the media is for
     → (verified email | None, "whatsapp:+…")
   for each OutboundFile:
     create_share_from_bytes(agent_name, f.content,    ← FILES-001 reuse
         display_name=f.filename, expires_in=3600,      (1h TTL; reaper purges)
         created_by=agent_name,
         addressed_to_email=…, addressed_to_channel=…)  → {url, mime_type, size_bytes}
       · HTTPException/any error → WARN + skip (never aborts text or siblings)
     classify:
       · url not https://         → text-link fallback (public_chat_url unset)
       · mime unsupported          → text-link fallback
       · size > WhatsApp cap       → text-link fallback
       · else                      → MediaUrl
   → (media_urls, fallback_links)
        │
        ▼
body = markdown(agent_text) + "\n\n" + fallback links (verbatim, NOT markdownized)
   1. send text body first (chunked) — survives total media failure
   2. one _send_message(..., media_url=...) per file  (WhatsApp = 1 media/msg)
```

Key decisions (#1315):
- **Why FILES-001 + URL, not direct upload**: Twilio's WhatsApp send only accepts
  a publicly-fetchable `MediaUrl`. The unauthenticated `/api/files/{id}?sig=`
  endpoint (192-bit token, constant-time compare, `attachment` + `nosniff`) is
  exactly that. `create_share_from_bytes` is the bytes-input twin of
  `create_share`; both share `_persist_and_register` (MIME-blocklist → quota →
  disk-check → persist → DB → URL).
- **Short 1h TTL** (`_OUTBOUND_MEDIA_EXPIRES_IN`): Twilio fetches the URL within
  seconds; the cleanup-service reaper (`_sweep_shared_files`) purges expired
  shares, so the public link doesn't linger. NOT revoke-after-send — Twilio's
  fetch is async *after* the POST 2xx, so revoking on the ack would race it.
- **Caps** (`_outbound_media_cap_for_mime`): image/audio/video ≈5 MB, documents
  (`text/*` + json/xml/pdf/yaml/sql/js) ≈16 MB; `application/octet-stream` /
  unknown → undeliverable → text link. Classified on the *detected* MIME (the
  download endpoint serves `Content-Type: mime_type`, which Twilio reads to
  render the media), not the code-fence `language` hint.
- **`file_sharing_enabled` gate**: outbound media reuses the same public storage
  + quota as the `share_file` MCP tool, so it honors the same per-agent toggle.
  Off → files are not delivered as media (the `(see attached: …)` placeholder
  text remains) + WARN.
- **Idempotency**: none added — `twilio_webhook` dedups inbound by `MessageSid`
  before dispatch, so `send_response` (and each mint) runs exactly once.

## Flow: Proactive messaging (`_deliver_whatsapp`)

```
proactive_message_service.send_message(agent, email, text, channel="whatsapp")
        │
        ▼
_deliver_whatsapp(agent_name, recipient_email, text)
   1. binding = db.get_whatsapp_binding(agent_name)
       → raise RecipientNotFoundError if no binding
   2. chat_link = db.get_whatsapp_chat_link_by_verified_email(binding.id, email)
       → raise RecipientNotFoundError if no prior verified user with this email
   3. auth_token = db.get_whatsapp_auth_token(agent_name)
   4. text = adapter.format_response(text)  ← markdown conversion
   5. adapter._send_message(account_sid, auth_token, from_number,
                            messaging_service_sid, to=phone, body=text)
   6. return DeliveryResult(success, channel="whatsapp", message_id=sid)
```

**Important**: WhatsApp is NOT in the default `auto` channel fallback
(`["telegram", "slack", "web"]`). Callers must pass `channel="whatsapp"`
explicitly. Rationale: Twilio enforces a 24-hour session window for
business-initiated freeform messages — outside the window Twilio returns
error `63016`. Including WhatsApp in `auto` would cause intermittent silent
failures for inactive recipients. Phase 3 (approved message templates) will
revisit this once template support lands.

## Security

### Webhook authentication
**Two-factor gate**:
1. `webhook_secret` in URL path — random 32-byte token, stored encrypted in DB,
   resolves to the right binding; unknown secrets return 200 (no leak)
2. `X-Twilio-Signature` — HMAC-SHA1 of `URL + sorted form params`, keyed on the
   agent's AuthToken, verified by `twilio.request_validator.RequestValidator`.
   Uses `hmac.compare_digest` internally (constant-time).

### Credential handling
- **AuthToken**: AES-256-GCM encrypted via shared `CredentialEncryptionService`
  (same as Slack/Telegram); never logged in full
- **AccountSid**: stored plaintext (public identifier — appears in URLs by design)
- Log masking: phone numbers rendered as `whatsapp:+141***5309` in error paths

### SSRF defense on media downloads

Inbound media is a **two-hop** fetch, and the redirect is the normal path for
every attachment — not a large-media exception:

1. `https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages/{sid}/Media/{sid}`
   — HTTP Basic auth (AccountSid:AuthToken), `follow_redirects=False`
2. Twilio answers **302** with `Location: https://mms.twiliocdn.com/...`
   (a short-lived signed URL, ~4h — treat it as a bearer capability; never log it)
3. The target is re-validated, then followed **without** auth

**Two-tier allowlist** (`whatsapp_adapter`), scheme must be `https`:

| Tier | Constant | Hosts | Used at |
|---|---|---|---|
| Source (credentialed) | `_TWILIO_MEDIA_SOURCE_HOST_SUFFIXES` | `*.twilio.com` | webhook parse gate + hop 1 |
| Redirect target | `_TWILIO_MEDIA_ALLOWED_HOST_SUFFIXES` | `*.twilio.com`, `*.twiliocdn.com` | hop 2+ only |

Only the redirect tier admits the CDN, so the tenant's AuthToken is never sent to
a CDN host. Leading-dot suffix matching refuses `eviltwiliocdn.com` and
`twiliocdn.com.evil.com`; `urlparse().hostname` defeats userinfo
(`https://mms.twiliocdn.com@evil.com/`) spoofs.

`follow_redirects=False` stays and **every** hop is re-validated before it is
issued — nothing is ever blind-followed. The follow budget is
`_MAX_MEDIA_REDIRECTS` (3 redirects, i.e. ≤4 requests) rather than exactly one,
so a future Twilio `302 → 302` chain degrades to "still works" instead of
silently reproducing #1932.

**Supported configuration:** accounts with *HTTP Basic Authentication for media*
enabled — that setting is what makes Twilio redirect to `mms.twiliocdn.com`. It
is **opt-in** in the Twilio Console. Without it Twilio redirects to
`s3-external-1.amazonaws.com`, which is deliberately **not** allowlisted:
that host is path-style (`/<any-bucket>/<key>`), so allowlisting it would admit
arbitrary attacker-controlled content under an allowlisted host — a bypass
primitive, not a widening. Such an account logs
`Refusing off-domain media redirect to host=...`. (This redirect-target behaviour
is vendor-documented and confirmed on one live account — re-check it here first
if the fix ever underdelivers.)

The allowlist is a **hardcoded constant with no env override** (#1932): it gates a
fetch carrying a *tenant's* credential, while env is a *platform*-scope control.
An env knob would let one operator-level actor redirect every tenant's AuthToken.
If an escape hatch is ever genuinely needed, the shape is an admin DB setting with
an audit trail (`agent_service/helpers.py::validate_base_image`) — never env.

Bodies are capped at `_WA_MEDIA_DOWNLOAD_MAX_BYTES` (16 MB transport guard, parity
with Telegram/Slack — it bounds what is *accepted*, not what is buffered);
`upload_service`'s per-type policy caps still apply downstream, as does its
`UNSUPPORTED_MIMES` policy (`audio/*` is fetched successfully and then
rejected by that channel-agnostic gate). A relative `Location` fails closed (no
`https` scheme).

### Proxy-header correctness
- nginx already sets `X-Forwarded-Proto $scheme` (`src/frontend/nginx.conf:30`)
- uvicorn runs with `--proxy-headers --forwarded-allow-ips='*'` so `request.url`
  reconstructs to `https://public.example.com/...` — which is the URL Twilio
  signed. Without these flags, every signature check would fail.

## Deployment Prerequisite

Twilio webhooks arrive at `public.your-domain.com/api/whatsapp/webhook/*`,
which goes through Cloudflare Tunnel path filtering.

**Admins must add the path to the Cloudflare Tunnel ingress rules** (manual
dashboard step — see `docs/requirements/PUBLIC_EXTERNAL_ACCESS_SETUP.md`):

| Route | Service |
|-------|---------|
| `/api/whatsapp/webhook/*` | `http://backend:8000` (or `http://frontend:80` if frontend nginx proxies `/api/*`) |

Without this rule, Twilio webhooks return 404 at the Cloudflare edge and never
reach the backend — the UI surfaces a yellow banner reminding the admin.

### Verification
```bash
PUBLIC=https://public.your-domain.com
# Should NOT return 404 (returns 200 empty TwiML for unknown secret):
curl -s -o /dev/null -w "%{http_code}\n" -X POST "$PUBLIC/api/whatsapp/webhook/test"
```

## Database Schema

```sql
CREATE TABLE whatsapp_bindings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_name TEXT NOT NULL UNIQUE,
    account_sid TEXT NOT NULL,
    auth_token_encrypted TEXT NOT NULL,          -- AES-256-GCM
    from_number TEXT NOT NULL,                   -- 'whatsapp:+E164'
    messaging_service_sid TEXT,                  -- optional, preferred over from_number
    display_name TEXT,                           -- friendly_name from Twilio
    is_sandbox INTEGER DEFAULT 0,                -- auto-detected
    webhook_secret TEXT NOT NULL UNIQUE,
    webhook_url TEXT,                            -- computed from public_chat_url
    enabled INTEGER DEFAULT 1,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT
);
CREATE INDEX idx_whatsapp_bindings_agent ON whatsapp_bindings(agent_name);
CREATE INDEX idx_whatsapp_bindings_webhook ON whatsapp_bindings(webhook_secret);

CREATE TABLE whatsapp_chat_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    binding_id INTEGER NOT NULL REFERENCES whatsapp_bindings(id),
    wa_user_phone TEXT NOT NULL,                 -- 'whatsapp:+E164'
    wa_user_name TEXT,                           -- Twilio ProfileName
    session_id TEXT,
    verified_email TEXT,                         -- #311 Phase 2
    verified_at TEXT,
    message_count INTEGER DEFAULT 0,             -- #1533: inbound DMs, bumped by record_inbound(); not backfilled
    last_active TEXT,                            -- #1533: record_inbound() is its only live writer
    created_at TEXT NOT NULL,
    UNIQUE(binding_id, wa_user_phone)
);
CREATE INDEX idx_whatsapp_chat_links_binding ON whatsapp_chat_links(binding_id);
```

## Twilio Setup (user responsibility)

### Development — Sandbox
1. Twilio Console → Messaging → Try WhatsApp
2. Copy AccountSid + AuthToken
3. Sandbox sender is `whatsapp:+14155238886` (shared across Twilio users)
4. Users opt in by sending `join <sandbox-keyword>` from their phone
5. In Trinity: Agent Detail → **Settings › Channels** → WhatsApp → paste credentials +
   `whatsapp:+14155238886` as from-number
6. Copy the webhook URL from Trinity → paste into Twilio Sandbox → "When a
   message comes in" (HTTP POST)

### Production
1. Twilio Console → Senders → register WhatsApp sender (requires Meta Business Manager linkage, 24–48h display-name approval)
2. Paste production AccountSid + AuthToken + sender from-number into Trinity
3. Configure the webhook URL on the registered sender in Twilio Console

## Twilio Error Codes (logged, not user-facing)

| Code | Meaning | Our handling |
|------|---------|--------------|
| 21211 | `To` number is not a valid WhatsApp number | Log, skip |
| 21408 | Region not enabled for WhatsApp | Log, skip |
| 63016 | Freeform message outside 24-hour customer-service window | Log — MVP limitation; templates come in Phase 3 |

## Turn Tier of a Verified Sender (abilityai/trinity-enterprise#1625)

A conversation whose chat link holds a `/login`-verified address that matches an account with access to the agent is rated as that account (the owner or an admin `owner`, a shared person `(share, person, uid)`). Only while the link's `verified_at` is strictly under 30 days old (`config.CHAT_LINK_MATCH_MAX_AGE_DAYS`) and not before the account's `created_at`: `resolve_verified_email` reads the address and `verified_at` from one row (`db.get_whatsapp_verified_link`) and puts the time on the message for `door_match`; an older link, a missing or unreadable time, or an account created after the code is a visitor until a fresh `/login <code>` rewrites `verified_at`. Stated limit: an account that existed before the link and later binds its address (an email change with a code, setup binding the admin's address) is bounded only by the 30 days. `/login <code>` is charged to the address's sign-in budget (5 wrong codes in 15 minutes, the web sign-in's bucket, so wrong guesses here also lock that address's web sign-in for the window). See [Unified Channel Access Control](unified-channel-access-control.md#the-turn-is-rated-as-the-matched-account-abilityaitrinity-enterprise1625).

## Related

- `docs/memory/feature-flows/telegram-integration.md` — closest precedent; diffs noted in this doc
- `docs/memory/feature-flows/slack-channel-routing.md` — SLACK-002 adapter abstraction
- `docs/requirements/PUBLIC_EXTERNAL_ACCESS_SETUP.md` — Cloudflare Tunnel ingress config
- `src/backend/adapters/message_router.py` — channel-agnostic pipeline (unchanged by this feature)
