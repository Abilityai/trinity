# Feature: Google Chat Incoming Webhooks (GCHAT-WEBHOOK)

## Overview
An agent posts into Google Chat spaces through per-agent, named incoming webhooks. One-way: nothing comes back from Chat, so anything that needs a person carries an "Answer in Trinity" link to the exact item. Requirements: `requirements/public-access.md` §15.1j.

## Entry Points
- **UI**: Agent → Sharing → Channels → Google Chat (`src/frontend/src/components/GoogleChatWebhooksPanel.vue`, store `stores/googleChatWebhooks.js`)
- **API**: `GET /api/agents/{name}/google-chat-webhooks` (masked list, person) · `PUT …/{webhook_name}` (create / replace URL / settings, `require_interactive`) · `DELETE …/{webhook_name}` (person) · `POST …/{webhook_name}/test` (person) · `GET …/targets` (agent-callable) · `POST …/{webhook_name}/messages` (agent-callable, `send_group_message` tool gate + ent#665 intent key)
- **MCP**: `list_channel_groups` / `send_group_message` with `channel_type: "google_chat_webhook"` (`src/mcp-server/src/tools/channels.ts`)
- **Operator queue**: `ask_service.raise_ask` and the file-channel ingest call `google_chat_webhook_notify.notify_raised`; `register()` adds an ask-sink ending observer at startup (`main.py`)
- **Deep link**: `/operations?item=<id>` (`views/Operations.vue` shows that one item on a page of its own; `operatorQueue.loadItem` reads it by id when the list does not hold it — OPS-001-LINK) and `/workspace/inbox?item=ask:<id>` (PortalInbox)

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

## Cards, threads, approval
- **Threads** (GCHAT-WEBHOOK): `thread.threadKey` goes in the message body with `messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD` (the `threadKey` query parameter is deprecated and answered 403). On a 403 the client re-posts once unthreaded and `last_error` records it.
- **Cards** (GCHAT-CARDS): `card` on `…/messages` / `send_group_message` is a `GoogleChatCard` (alert, digest, resolved, announcement) rendered by `services/google_chat_cards.py` to cardsV2; `message` becomes the short notification text. Links must sit under `FRONTEND_URL`. Snapshots: `tests/unit/fixtures/google_chat_cards/`.
- **Approval** (GCHAT-APPROVAL): a binding with `requires_approval` (person-only PUT) holds every agent post in `google_chat_webhook_held_posts` and raises an operator-queue approval ask (`gate-chatpost-…`, Approve/Reject, 24 h expiry). `approval_notice` (`<agent>/<webhook>`) gets an "Approval needed" card with a "Review in Trinity" button. The ask-ending observer delivers an approved post exactly once (status CAS pending → sending → sent|failed); reject, cancel or expiry never posts; `reconcile()` runs at startup and before each hold. Test and operator-queue notices are off for such a binding. Audit: `platform_audit` rows `gchat_post_<held|approved|rejected|expired|sent|failed>`.
- **Quiet hours** (GCHAT-QUIET): `quiet_hours: {timezone, days, start, end, bypass_min_priority}` on PUT (`{}` clears; validated by `services/google_chat_quiet_hours.py`, stored as JSON in `google_chat_webhooks.quiet_hours`). `binding_service.send` calls `hold_if_quiet(hook, priority)`: outside the window, below the bypass, it raises `QuietHoursHeld` → 409 `{code: held_quiet_hours, opens_at, retry_after_seconds}` + `Retry-After` + `X-Trinity-Error-Code`; nothing is posted or recorded on the binding. `post_agent_message` checks before the caps (a held post spends no budget). The notifier logs a held notice and drops it (the item stays in the queue). `deliver` (approved held posts) is not gated. MCP `send_group_message` takes `priority` and returns `held_quiet_hours: true, opens_at`; `list_channel_groups` shows `quiet_now`/`opens_at`. Refused, not queued: callers batch what waited into one digest at the window's open.
- **Copy a URL** (GCHAT-WEBHOOK): `copy_url_from: "<agent>/<webhook>"` on PUT reuses another binding's URL, read server-side; the person must own (and, for an agent key, reach) the source agent; unknown and not-owned both answer 404.

## Limits
- 1 message/second per space (paced via `rate_limiter`, waits up to 5 s), 429 → up to 3 attempts with `Retry-After` or 2^n backoff (max 8 s), then 429 to the caller.
- Agent posts: 100/hour/agent, 20/minute/binding; 4000 characters. Notices: 30/hour/binding.
- A space manager can delete the webhook, or a Workspace admin can disable incoming webhooks; posts then fail and `last_error` shows the status.

## Tests
- `tests/unit/test_google_chat_webhook_client.py` — parsing/SSRF, masking, payload, threads, cards, 429, redirects, log redaction
- `tests/unit/test_google_chat_webhook_storage.py` — encryption at rest, replace, settings, bookkeeping, delete
- `tests/unit/test_google_chat_webhook_binding_service.py` — set/describe/delete, prefix, Test text, agent post, deep-link cards
- `tests/unit/test_google_chat_cards.py` — cardsV2 shape against Google's limits, snapshots, escaping, announcements, approval notice
- `tests/unit/test_google_chat_webhook_approval.py` — hold, notice, approve once, reject/expire/cancel, replay, bypass, flag flips, reconcile
- `tests/unit/test_google_chat_webhook_quiet_hours.py` — validation, window edges, next open across weekends and both DST changes, every send path held or bypassed, the 409 body
- `tests/unit/test_google_chat_webhook_notify.py` — URL building, which posts get a button, fallback text, follow-ups
- `src/mcp-server/src/tools/channels_google_chat.test.ts`; `src/frontend/tests/unit/googleChatWebhooksPanel.mount.spec.js`, `operationsDeepLink.mount.spec.js`
