# Feature: Trusted-Header SSO

## Revision History

| Date | Changes |
|------|---------|
| 2026-12-05 | Initial documentation: `POST /api/auth/sso`, the two peer checks (backend + nginx), allow-list provisioning, the login page's automatic attempt and **Continue with SSO** button. |

## Overview

Sign-in behind an authenticating reverse proxy. The proxy (oauth2-proxy, or any proxy that sets a verified-identity header and overwrites a client's value) owns the public port and verifies the person against the identity provider. Trinity turns the identity header it sets into the same session an email-code sign-in mints. Off by default. Requirements: `requirements/auth.md` §2.14. Trust boundary: `architecture/security.md` §1b.

## User Story

As an operator whose organisation already runs single sign-on, I want people who passed the proxy to land in Trinity without a second, emailed code, while only the people on the allow-list get an account and an admin still decides their role.

## Topology

```
browser ──► authenticating proxy (pinned on trinity-proxy-network, e.g. <prefix>.10)
               │  sets X-Forwarded-Email from the verified ID token, overwriting any client value
               ▼
            frontend nginx (<prefix>.2)
               │  forwards X-Forwarded-Email / -User / -Preferred-Username only when
               │  $realip_remote_addr == TRINITY_SSO_PROXY_ADDR; empty (removed) otherwise
               ▼
            backend  POST /api/auth/sso
                     believes the header only when the socket peer ∈ TRUSTED_HEADER_AUTH_PROXY_CIDRS (<prefix>.2/32)
```

## Entry Points

- **UI**: `/login` — automatic attempt on load; **Continue with SSO** button (`data-testid="login-trusted-sso"`) after a sign-out or a failed attempt; "Use another sign-in method" reveals the email-code form and Admin Login.
- **API**: `GET /api/auth/mode` → `trusted_header_sso_enabled`; `POST /api/auth/sso` (unauthenticated, optional body `{"client": "web"}`).

## Frontend Layer

- `src/frontend/src/stores/auth.js`
  - `detectAuthMode()` reads `trusted_header_sso_enabled` (only an explicit `true`; an older backend reads as off).
  - `loginWithTrustedHeader({ silent })` posts `{client: 'web'}`; a 2FA response hands over to the existing challenge step; a 403 `permission denied` always shows the "not on the list" message; other failures are shown only when not `silent`.
  - `logout()` sets the per-tab `sessionStorage` key `trinity.sso.autoSuppressed` so the login page does not sign the tab straight back in through the still-live proxy session; a successful SSO sign-in clears it.
- `src/frontend/src/views/Login.vue` — `onMounted` runs the silent attempt unless suppressed; `ssoOnlyView` shows the SSO button with the other methods behind a link.

## Backend Layer

- `src/backend/services/trusted_header_auth.py` — configuration (`load_config` / cached `get_config`, never raises; invalid → `error` set → unusable), `socket_peer` (reads `scope["trinity.client_address"]["peer"]` from `utils/client_ip`), `asserted_email` (peer check, then exactly one header value that is one address), `is_fixed_admin_account`, `role_upgrade` (raise-only).
- `src/backend/routers/auth.py::trusted_header_sso_login`
  1. 404 when the switch is off; 403 `setup_required` before first-time setup.
  2. `asserted_email` — any refusal → 403 `sso_refused`.
  3. Allow-list check (`_email_allow_listed`) — not listed → 403 `permission denied`, no account.
  4. Account + allow-list role lookup — a failure refuses (fail closed).
  5. Fixed admin account → 403 `sso_refused`.
  6. Existing account: raise to the allow-list role if higher (`db.update_user_role`, `live_connections.notify_account_changed`, audit `authorization/role_change` with `method: sso`).
  7. `_complete_email_login(..., "sso", interactive=<client web>, refuse_admin=True)` — creates a new account with the allow-list `default_role` (`get_or_create_email_user`), re-checks the fixed admin account on the resolved row, runs the 2FA gate, mints the JWT, audits `login_success`.
- Refusals: `_sso_login_refused` logs and audits `authentication/login_failed` with `{method: sso, reason, email, peer}`; it does not charge the login rate-limit buckets.

## nginx Layer

- `src/frontend/nginx.conf` — `geo $realip_remote_addr $sso_proxy_peer` (default 0, includes `/etc/nginx/generated/sso-proxy.conf`) and three `map`s to `$sso_forwarded_*`.
- `src/frontend/nginx-server.conf` — every location that proxies to the backend sets the three headers to the mapped values.
- `src/frontend/render-nginx.sh` — writes `sso-proxy.conf` from `TRINITY_SSO_PROXY_ADDR` (validated IPv4, not the gateway) or an empty file.

## Error Handling

| Case | Status | Detail |
|------|--------|--------|
| Switch off | 404 | `Not Found` |
| Setup not completed | 403 | `setup_required` |
| Misconfigured, untrusted peer, header missing / repeated / malformed, fixed admin account, lookup failure | 403 | `sso_refused` |
| Email not on the allow-list | 403 | `permission denied` |

## Testing

- `tests/unit/test_trusted_header_sso.py` — disabled by default (404, not advertised); a forged header from an untrusted peer refused, including with `X-Forwarded-For` naming nginx; accepted from the trusted peer; header validation; provisioning from the allow-list role (admin and user); raise-only role changes; fixed admin refused; fail-closed lookups; refusals audited without rate-limit charge; dangerous CIDR entries disable the feature.
- `tests/unit/test_trusted_header_sso_nginx.py` — `render-nginx.sh` output and refusals; the geo keys on `$realip_remote_addr` and defaults to strip; every backend location gates the headers; compose and `.env.example` ship it off.
- `src/frontend/tests/unit/loginTrustedHeaderSso.spec.js` — store and Login view behaviour.

## Related

- [email-authentication.md](email-authentication.md) — the allow-list and the session this flow reuses.
- [admin-login.md](admin-login.md) — the break-glass path SSO never replaces.
