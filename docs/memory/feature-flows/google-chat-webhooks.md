# Feature: Google Chat Incoming Webhooks (GCHAT-WEBHOOK)

## Overview
An agent posts into Google Chat spaces through per-agent, named incoming webhooks. One-way: nothing comes back from Chat, so anything that needs a person carries an "Answer in Trinity" link to the exact item. Requirements: `requirements/public-access.md` §15.1j.

## Entry Points
- **UI**: Agent → Sharing → Channels → Google Chat (`src/frontend/src/components/GoogleChatWebhooksPanel.vue`, store `stores/googleChatWebhooks.js`)
- **API**: `GET /api/agents/{name}/google-chat-webhooks` (masked list, person) · `PUT …/{webhook_name}` (create / replace URL / settings, `require_interactive`) · `DELETE …/{webhook_name}` (person) · `POST …/{webhook_name}/test` (person) · `GET …/targets` (agent-callable) · `POST …/{webhook_name}/messages` (agent-callable, `send_group_message` tool gate + ent#665 intent key)
- **MCP**: `list_channel_groups` / `send_group_message` with `channel_type: "google_chat_webhook"` (`src/mcp-server/src/tools/channels.ts`)
- **Operator queue**: `ask_service.raise_ask` and the file-channel ingest call `google_chat_webhook_notify.notify_raised`; `register()` adds an ask-sink ending observer at startup (`main.py`)
- **Deep link**: `/operations?item=<id>` (`views/Operations.vue` + `operatorQueue.focusItem`) and `/workspace/inbox?item=ask:<id>` (PortalInbox)

## Flow
```
routers/google_chat_webhooks.py
  → services/google_chat_webhook_binding_service.py   validation, prefix, cards, caps, error mapping
      → services/google_chat_webhook.py                URL parse (SSRF guard), mask, pacing, 429 backoff, POST
      → services/trinity_links.py                      absolute links from FRONTEND_URL
      → db/google_chat_webhooks.py                     envelope-encrypted URL (Invariant #12)
services/google_chat_webhook_notify.py                 operator-queue notices + same-thread follow-ups
```

## Security
- URL = credential: envelope only, masked in every read, redacted from httpx/httpcore logs, never in an error body (status only). Rotated by `scripts/deploy/rotate-credential-key.py`.
- SSRF: exact `chat.googleapis.com`, https, port 443, `/v1/spaces/<id>/messages`, query `key` + `token` only; rebuilt canonically; `follow_redirects=False`; OTel httpx instrumentation removed from the client so the URL is not exported in spans.
- Grant vs use: binding CRUD and Test are human-only; the agent may list targets and post (census: `_route_census.py`, `_grant_guard_scan.py`, `agent_route_tiers.json`).
- A card's text is HTML-escaped (Chat renders a subset of HTML in card text).

## Limits
- 1 message/second per space (paced via `rate_limiter`, waits up to 5 s), 429 → up to 3 attempts with `Retry-After` or 2^n backoff (max 8 s), then 429 to the caller.
- Agent posts: 100/hour/agent, 20/minute/binding; 4000 characters. Notices: 30/hour/binding.
- A space manager can delete the webhook, or a Workspace admin can disable incoming webhooks; posts then fail and `last_error` shows the status.

## Tests
- `tests/unit/test_google_chat_webhook_client.py` — parsing/SSRF, masking, payload, threads, cards, 429, redirects, log redaction
- `tests/unit/test_google_chat_webhook_storage.py` — encryption at rest, replace, settings, bookkeeping, delete
- `tests/unit/test_google_chat_webhook_binding_service.py` — set/describe/delete, prefix, Test text, agent post, deep-link cards
- `tests/unit/test_google_chat_webhook_notify.py` — URL building, which posts get a button, fallback text, follow-ups
- `src/mcp-server/src/tools/channels_google_chat.test.ts`; `src/frontend/tests/unit/googleChatWebhooksPanel.mount.spec.js`, `operationsDeepLink.mount.spec.js`
