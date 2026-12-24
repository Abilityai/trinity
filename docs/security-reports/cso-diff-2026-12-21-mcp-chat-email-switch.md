FULL RUN OVERDUE since 2026-10-30 (last full run 2026-09-30)

# /cso --diff — the MCP chat email sign-in and the email-login switch (2026-12-21)

**Scope**: commit `840fae556` against dev `148591d8d` (audited as `a40dcc9f9` on `efdd6bd5b`; the rebase changed no line of it, and dev's new commit touches none of the files below): `src/backend/services/mcp_auth_service.py`, two test files, three docs. The shared trigger (`security-trigger.sh`, toolkit `48e331a`) printed `gate` for `mcp_auth_service.py`, so the scope is that file plus its siblings: `routers/mcp_auth.py` (`/request`, `/verify`), the web email login in `routers/auth.py`, and the MCP tools in `src/mcp-server/src/tools/auth.ts`. cso 1.3.0, daily gate. Not a full run.

**Result**: 0 findings. No hypotheses. The change only narrows a door.

## What changed in the attack surface

- No route, no schema, no dependency, no agent-context ingress.
- `POST /api/internal/mcp-auth/request`: with the administrator's email-login switch off, no code is made or sent. The answer is the same constant 202.
- `POST /api/internal/mcp-auth/verify`: with the switch off, every code is refused with the usual 401 before it is redeemed, so it is not spent and no account is made.
- A setting that cannot be read counts as off.

## Controls challenged

- The router's dependencies (`X-Internal-Secret`, `MCP_INLINE_AUTH_ENABLED`) are unchanged and still cover all five routes.
- Order: the login policy, then the switch, then the shared address budget. A switched-off door spends no address's budget.
- Enumeration: the switch is install-wide (already public through `GET /api/auth/mode`), and on `/request` it is read in the background task after the 202, so it adds no per-address signal.
- Failure direction: the reader fails closed and says so in its docstring. It catches the read error itself, so no `getattr` default or bare `pass` sits in the path.
- Account creation: `get_or_create_email_user` has one caller on this door, after the switch. The chat route matches an existing account (`turn_tier_service.door_match`) but never creates one.
- Logging: the new lines carry no address and no code.
- Tests: `tests/unit/test_848_mcp_inline_auth.py` and `tests/unit/test_ent849_email_code_policy.py`, 122 passed. Each new check was proved by a hand change at its line (11, each red).

## Variants

- The web email login (request, verify, hand-off) already reads the switch.
- The MCP tools `request_login` / `verify_login` are fixed through the backend.
- The account email bind, the Telegram, WhatsApp and Slack email checks, the public-link email check and the Workspace sign-in make no platform account or platform session: not affected. The agent invite sends no code and already reads the switch.
- There is no agent-server or WebSocket twin.

## Decided with the change, not findings

- A session signed in before the switch is turned off is not ended. It ends with its connection or its expiry, as a web session's token is not ended either. Every call still re-checks the agent's access.

## Coverage gaps

- The stack CVE quicklist was not re-assessed: the diff changes no pin. It is due in the overdue full run.
- Phases 3 to 6, 8 and 11: no dependency, workflow, infrastructure, integration, agent-shipped or data-store change in the diff.
- Guard tests outside the two files above were not run in this pass (the route census, enumeration uniformity, the admin gate). The diff adds no route and no gate dependency.
- No Docker pass (not a full run).
