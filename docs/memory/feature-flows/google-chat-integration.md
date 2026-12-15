# Google Chat Integration (GCHAT-001)

**Requirement**: [public-access.md §15.1j](../requirements/public-access.md)
**Extends**: SLACK-002 `ChannelAdapter` abstraction (Invariant #9)
**Operator guide**: [docs/user-docs/integrations/google-chat-app.md](../../user-docs/integrations/google-chat-app.md)

Two-way Google Chat for one agent per Chat app. People reply in the agent's thread, @mention the app, or DM it, and the answer lands in the same thread. The agent can also post into allowed spaces on its own (MCP `send_group_message`), and a reply in that thread continues the same conversation.

## Why pull, not push

The primary transport is **outbound only**: the Chat app is configured with a Cloud Pub/Sub connection, and Trinity pulls the subscription over the Pub/Sub REST API and replies over the Chat REST API. No public URL, no inbound connection. An install on a VPN-only network works unchanged. An HTTP endpoint mode is a documented seam (module docstring of `adapters/transports/google_chat_pubsub.py`), not built.

## Binding model

- One row per agent in `google_chat_bindings` (PK `agent_name`). The Pub/Sub subscription is the routing key: binding a subscription already bound to another agent is a 409.
- The credential envelope (`credentials_encrypted`, Invariant #12) holds the service-account key JSON, project id and the full subscription path. The key is write-only: `describe()` returns the service-account email and subscription, never the key.
- Guards: `allowed_spaces` (required for space traffic; empty = no space is answered), `allowed_emails` (optional sender allow-list, case-insensitive), `allow_direct_messages`, `allow_proactive` (agent posting consent, default off), `enabled`.

## Inbound flow

```
Google Chat ──publish──> Pub/Sub topic ──> pull subscription
                                              │  (Trinity pulls, HTTPS out)
lifespan _start_google_chat_transport         ▼
  GoogleChatPubSubTransport.start()   per binding: _binding_loop
    reconcile() every 30 s              run_once(binding)
                                          try_acquire_lease  gchat:pull:leader:<agent>  (SET NX EX 90, fail-open)
                                          token_cache.get_token  (RS256 JWT bearer grant, scopes chat.bot + pubsub)
                                          google_chat_service.pull(max 10)
                                          process_received(view, msg) for each
                                            decode_pubsub_message   (poison → ack + drop)
                                            ADDED/REMOVED_FROM_SPACE → audit, ack
                                            adapter.evaluate → (NormalizedMessage | None, verdict)
                                              bot sender / ignored type / empty / not_active_thread → ack
                                              space_not_allowed / dm_not_allowed / email_not_allowed
                                                 → audit google_chat_inbound_refused (sender email), ack
                                            claim_message: idempotency_service.begin("google_chat:<agent>", message.name)
                                              error → NOT acked (Pub/Sub redelivers)
                                              replay → ack + drop
                                            create_task(router.handle_message(adapter, msg))
                                            audit google_chat_inbound_accepted (sender email)
                                          sleep(0), then acknowledge(ack_ids)
                                        task end → complete_message(decision), record_event
```

The router (`adapters/message_router.py`) runs the shared steps: `get_agent_name` (binding enabled), `get_bot_token` (the agent name as an opaque handle, never the key), access policy with `resolve_verified_email` = the Google-asserted sender email, session lookup, execution, then `adapter.send_response`.

### Session mapping

- Space thread: `<space>:<thread>` — `session_key_for_thread`, shared by inbound and outbound so an agent post and a reply in its thread are one session.
- DM: `<space>:dm:<sender>` — per sender.

### Event shapes accepted

1. Chat interaction event (`type: MESSAGE`, `ADDED_TO_SPACE`, `REMOVED_FROM_SPACE`) — the Pub/Sub connection's format.
2. The Workspace add-on envelope (`chat.messagePayload` / `addedToSpacePayload` / `removedFromSpacePayload`) — normalised to the same shape.
3. Workspace Events CloudEvent (`ce-type: google.workspace.chat.message.v1.created`) — accepted only inside a thread that already has a Trinity session (`not_active_thread` otherwise), so a space-wide subscription never makes the agent answer every message. A message that arrives both as an @mention and a Workspace Event is one claim (same message name), so one turn.

### Loop guard

A message whose sender is a bot (`sender.type == BOT`, the app itself included) is never a turn.

## Outbound

- Replies: `GoogleChatAdapter.send_response` → `google_chat_service.create_message(token, space, text, thread_name)` with `messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD`. Markdown is converted to Chat formatting (`to_chat_text`) and split at 4000 chars. A refused reply is recorded as the binding's `last_error` and re-raised.
- Agent posts: `POST /api/agents/{name}/google-chat/messages` (MCP `send_group_message`, `channel_type: google_chat`, `chat_id` = space, `thread_ts` = thread name). Needs `allow_proactive` (403 `proactive_not_allowed`), an allowed space, a thread of that space; `intent_guard` for `idempotency_key`; rate limits 10/hour/space and 100/hour/agent (code constants). The post is persisted into the thread's session so a reply has it in context.

## Endpoints (`routers/google_chat.py`)

| Method | Path | Gate |
|---|---|---|
| GET | `/api/agents/{name}/google-chat` | owner, `require_person` (no secrets in the answer) |
| PUT | `/api/agents/{name}/google-chat` | owner, `require_interactive` (binds a credential) |
| PUT | `/api/agents/{name}/google-chat/settings` | owner, `require_person` |
| DELETE | `/api/agents/{name}/google-chat` | owner, `require_person` |
| POST | `/api/agents/{name}/google-chat/test` | owner, `require_person` |
| GET | `/api/agents/{name}/google-chat/spaces` | `AuthorizedAgentByName` (agent-callable, census `_SIB_READ`) |
| POST | `/api/agents/{name}/google-chat/messages` | `OwnedAgentByName` + `assert_tool_allowed("send_group_message")` (census `_SIB_MANAGE`) |

## Frontend

`components/GoogleChatChannelPanel.vue` + `stores/googleChat.js`, a "Google Chat app" `ChannelConfigRow` in `agent-settings/channels/MessagingRows.vue` (`utils/channelsPane.js::googleChatAppStatus`), beside the one-way "Google Chat" webhook row. Skeleton on first load, `LoadFailed` on a failed read, `InlineError` for a failed verb, `ConfirmDialog` before disconnect. Mount spec: `tests/unit/googleChatChannelPanel.mount.spec.js`.

## Storage

`google_chat_bindings`: SQLite `db/schema.py` + `db/migrations.py::_migrate_google_chat_bindings`; PostgreSQL Alembic `0129_google_chat_bindings`; `db/tables.py`. Registered in `db/agent_cleanup.py` `AGENT_REFS` (CASCADE: deleted with the agent, re-keyed on rename) and in `scripts/deploy/rotate-credential-key.py` `ENCRYPTED_COLUMNS`.

## Tests

`tests/unit/test_google_chat_auth.py`, `test_google_chat_adapter.py`, `test_google_chat_transport.py`, `test_google_chat_storage.py`, `test_google_chat_binding_service.py` — fixtures in `tests/fixtures/google_chat/`, no network.

## Limitations

- No attachments in either direction; no in-progress indicator.
- Un-mentioned thread replies need a Workspace Events subscription (user auth, admin approval in many orgs) — not created by Trinity.
- HTTP endpoint mode not built.
