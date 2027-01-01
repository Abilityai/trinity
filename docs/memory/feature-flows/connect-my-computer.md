# Feature: Connect my computer (ent#1912)

## Overview
A signed-in person connects the coding agent on their own computer to this instance with one pasted line. The instance issues a one-time code; the agent trades it for one MCP key of the person's, and writes it to its own settings without ever showing it.

## User Story
As a person signed in to Trinity, I want to connect my coding agent without copying a key or installing a plugin, so that it can use this instance's tools as me.

## Entry Points
- **UI**: `src/frontend/src/components/settings/McpKeysTab.vue` — the **Connect my computer** button in the pane header → `ConnectComputerDialog.vue`
- **API**: `POST /api/mcp/connect-codes` (session), `POST /api/mcp/connect` (unauthenticated), `GET /api/mcp/connect/instructions` (unauthenticated)

## Frontend Layer
- `components/settings/ConnectComputerDialog.vue` — on the `BaseModal` shell. On open: a Workspace-only role ends at a sentence; otherwise `GET /api/settings/mcp-external-access` (off → a sentence, no code), then `POST /api/mcp/connect-codes` and, where the instance has private access (read through lazily imported stores), the private-instance note. Shows the line, Copy, a plain-text countdown from `expires_in_seconds`, **Get a new code**, and the plugin shortcut under a closed `<details>`. Close emits `closed`; the pane refetches its key list.
- `utils/connectComputer.js` — every sentence and the refusal-code → sentence map; no technical field name reaches the screen.

## Backend Layer
- `routers/mcp_connect.py`
  - `issue_connect_code` — `Depends(require_interactive)`; switch → per-person rate limit → `connect.issue_code` → audit `connect_code_issue` → `{code, expires_at, expires_in_seconds, instance_url, line, shortcut}` with `no-store`.
  - `exchange_connect_code` — IP budget → `parse_code` (shape, instance tag) → computer name → switch → `consume_code` (Lua) → `connect.complete_exchange(..., source="connect_code")` (re-check the person: `get_user_by_username`, `suspended_at`, `is_workspace_only_role`, `is_token_revoked`, `session_predates_user_revoke`; then `db.create_mcp_api_key(username, McpApiKeyCreate(name=computer_name, …))`; then audit `connect_code_exchange` + `key_create`) → `{api_key, key_id, key_name, connected_as, mcp_url, server_name, transport}` with `no-store`. `mcp_url` is `resolve_mcp_url(request)`.
  - `connect_instructions` — `connect.instructions_markdown(instance_url)`, `text/markdown`.
- `services/mcp_connect_service.py` — code generation/parsing, instance tag, hashing, `issue_code` and `consume_code` (both Lua scripts), `instructions_markdown`. The reusable step (#1930): `complete_exchange(request, payload, code_ref, computer_name, *, source, store=None, description=None)` re-checks the person, mints one `user` key (description default `KEY_DESCRIPTION`) and writes both audit rows, raising `ExchangeRefused`; `issue_code(..., jti=None, iat_ms=None, replace_live=True)` can issue without replacing the person's live code.
- `services/mcp_connect_instructions.md` — the procedure template; `{{INSTANCE_URL}}` is the only substitution.

## Data Layer
- Redis: `mcpconnect:live:<h>` (600 s), `mcpconnect:seen:<h>` and `mcpconnect:spent:<h>` (86400 s), `mcpconnect:user:<user_id>` (600 s). `<h>` is the SHA-256 of the normalised code.
- Database: one `mcp_api_keys` row per successful exchange (existing table, scope `user`).

## Side Effects
- Audit rows (`MCP_OPERATION`): `connect_code_issue`, `connect_code_exchange`, `key_create` (`source: connect_code`), `connect_code_refused`.
- No WebSocket broadcast; the key list refreshes when the dialog closes.

## Error Handling
| Case | Status | Code |
|---|---|---|
| Not a session / Workspace-only | 403 | `human_only` / `workspace_only` |
| Switch off / unreadable | 403 / 503 | `external_mcp_access_off` / `external_mcp_access_unverified` |
| Too many | 429 | `connect_rate_limited` |
| Redis unreachable | 503 | `connect_unavailable` |
| Bad code / foreign code | 400 | `connect_code_malformed` / `connect_code_other_instance` |
| Bad computer name | 422 | `computer_name_invalid` |
| Unknown / expired / used / replaced | 400 / 410 | `connect_code_unknown` / `_expired` / `_used` / `_replaced` |
| Session ended, suspended, removed | 403 | `connect_code_revoked` |
| Mint failed | 500 | `connect_failed` |

## Security Considerations
See `docs/memory/architecture/security.md` §2c.

## Testing
- `tests/unit/test_ent1912_connect_code_service.py` — format, TTL, single use under two threads, tombstones, Redis down, no plaintext in Redis.
- `tests/unit/test_ent1912_connect_routes.py` — gates, every refusal with zero keys created, revocation, ignored body scope, no-store, audit rows, no secret in logs, `mcp_url` from the real `resolve_mcp_url`.
- `tests/unit/test_ent1912_connect_instructions.py` — instructions route, each contract step, the exact line, the scope guard.
- `tests/unit/test_1930_connect_exchange_seam.py` — the reusable step: mint and audit with the given `source`, the given description stored (default kept), suspended person and mint failure refused; `replace_live=False` leaves the live code spendable.
- `src/frontend/tests/unit/connectComputer.spec.js`, `connectComputer.mount.spec.js` — the words; the pane gains only the button; every dialog state.

## Related Flows
- [mcp-api-keys.md](mcp-api-keys.md), [api-keys-page.md](api-keys-page.md), [platform-settings.md](platform-settings.md)
