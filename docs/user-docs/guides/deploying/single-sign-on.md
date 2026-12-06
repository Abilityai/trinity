# Single Sign-On Behind an Authenticating Proxy

If your organisation already runs single sign-on, Trinity can sign people in from the identity an authenticating reverse proxy has verified, instead of emailing them a code. The proxy does the OIDC or SAML work against your identity provider; Trinity trusts only the identity header the proxy sets, and only when the request really came through it.

This is **off by default** and applies to production and hosted installs (`docker-compose.prod.yml`, `docker-compose.hosted.yml`).

## What People See

- A person who has already signed in at the proxy opens Trinity and lands in it — no code, no click.
- After signing out, the login page shows **Continue with SSO**, with **Use another sign-in method** for the email code and Admin Login.
- A person whose email is not on the allow-list sees "Permission denied" and gets no account.

## Who Gets an Account, and With Which Role

- The email the proxy asserts must be on the allow-list (**Settings → Email Whitelist**).
- A first sign-in creates the person's account with the role on their allow-list entry. Choose that role when you add the entry.
- An existing account is raised to its allow-list role when that is higher; it is never lowered. Change roles in user management as usual.
- Nothing in a header can choose a role.
- The built-in admin account can never sign in this way. **Admin Login** with the password stays available as the break-glass path, and email-code sign-in keeps working.

## How Trust Works

Two checks, both on the network address a request actually arrives from:

1. The **backend** reads the identity header only from the bundled nginx (`TRUSTED_HEADER_AUTH_PROXY_CIDRS`).
2. **nginx** passes the identity headers on only when they come from your proxy's address (`TRINITY_SSO_PROXY_ADDR`), and strips them from every other caller.

A client that sends `X-Forwarded-Email` itself, directly to nginx, to the backend, or through the Cloudflare Tunnel, is refused.

## Setting It Up

The example uses [oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/); any proxy that verifies the person and **overwrites** the identity header on every request works the same way.

1. **Run the proxy on Trinity's ingress network with a fixed address.** In the proxy's own compose file, attach it to `trinity-proxy-network` and pin an address outside the reserved `.1`–`.5` and the dynamic pool `.128/25` — for example `172.30.0.10` with the default `TRINITY_PROXY_PREFIX`. Point its upstream at the frontend (`http://trinity-frontend:8080`) and have it pass the verified email: for oauth2-proxy, `--pass-user-headers=true` (it sets `X-Forwarded-Email`).
2. **Make the proxy the only way in.** Do not publish the frontend (`FRONTEND_PORT`) or the backend where clients can reach them around the proxy. The checks above refuse such a caller anyway, but keep the topology honest.
3. **Set these in `.env`** and recreate the backend and frontend:

   ```bash
   TRUSTED_HEADER_AUTH_ENABLED=true
   TRUSTED_HEADER_AUTH_HEADER=X-Forwarded-Email     # or X-Forwarded-User / X-Forwarded-Preferred-Username
   TRUSTED_HEADER_AUTH_PROXY_CIDRS=172.30.0.2/32    # the bundled nginx: <TRINITY_PROXY_PREFIX>.2
   TRINITY_SSO_PROXY_ADDR=172.30.0.10               # your proxy's pinned address
   ```

4. **Add people to the allow-list** with the role each should get.

A proxy whose session cookies are large may need bigger nginx request-header buffers than the defaults.

## Troubleshooting

| Symptom | Check |
|---|---|
| No **Continue with SSO** on the login page | `TRUSTED_HEADER_AUTH_ENABLED` is not `true`, or `TRUSTED_HEADER_AUTH_PROXY_CIDRS` is empty or invalid — the backend log names the bad entry. |
| "Single sign-on failed" | The backend log line `trusted-header SSO refused: reason=...` says why: `untrusted_peer` (the CIDR is not nginx's address), `missing_header` (the proxy does not send it, or `TRINITY_SSO_PROXY_ADDR` is not the proxy's address), `malformed_header` (the value is not one email address), `admin_account`. The same reason is in the audit trail. |
| The frontend container will not start | `TRINITY_SSO_PROXY_ADDR` must be one IPv4 address and not the network gateway. |
| "Permission denied" | Add the email to the allow-list. |
