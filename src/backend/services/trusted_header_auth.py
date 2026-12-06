"""Trusted-header single sign-on: sign in a person an authenticating reverse
proxy has already verified, without an emailed code.

The deployment this serves: an OIDC reverse proxy (oauth2-proxy) owns the
public port, verifies the person against the identity provider, and forwards
every request to the bundled nginx with the verified identity in a header it
always overwrites (`X-Forwarded-Email` by default). nginx proxies `/api/` to
this backend. `POST /api/auth/sso` turns that header into the same session an
email-code sign-in mints.

Trust is decided here, from two facts and nothing else:

* the feature is ON (`TRUSTED_HEADER_AUTH_ENABLED=true`; off by default), and
* the request's DIRECT TCP peer — the socket address, never a forwarded one —
  is inside `TRUSTED_HEADER_AUTH_PROXY_CIDRS` (empty by default, which refuses
  everyone).

The peer is read from what `utils/client_ip.ClientAddressMiddleware` records
as the socket peer before it rewrites `scope["client"]` to the forwarded
client, so no forwarding header can move a caller into the trusted set. In the
prod/hosted topology the only peer that should be listed is the bundled nginx
at `<TRINITY_PROXY_PREFIX>.2/32`. Agents (172.28.0.0/16), the platform network
(172.29.0.0/16), loopback, the ingress gateway (`.1`, the address every caller
of a published port arrives from) and the bundled cloudflared (`.3`, which
relays internet requests straight to the backend) are refused as entries, so a
misconfiguration cannot widen trust to them. nginx in turn forwards the header
only when ITS peer is the configured oauth2-proxy address
(`TRINITY_SSO_PROXY_ADDR`, `src/frontend/render-nginx.sh`), and strips it
otherwise.

Pure leaf: no routers, DB or services. The router applies the email-login
rules and mints the token: the email must be on the allow-list (otherwise 403
"permission denied" and no account); a first sign-in provisions the person's
own account with the role on their allow-list entry (admin included, when an
admin put it there); an existing account is raised to that role when it is
higher, never lowered. No role is ever read from a header.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
from dataclasses import dataclass
from typing import Optional, Tuple

from utils import client_ip as _client_ip
from utils.admin_identity import admin_username

logger = logging.getLogger(__name__)

ENV_ENABLED = "TRUSTED_HEADER_AUTH_ENABLED"
ENV_HEADER = "TRUSTED_HEADER_AUTH_HEADER"
ENV_CIDRS = "TRUSTED_HEADER_AUTH_PROXY_CIDRS"
DEFAULT_HEADER = "X-Forwarded-Email"

_TRUE = {"1", "true", "yes", "on"}
_HEADER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
# The identity headers oauth2-proxy sets with pass_user_headers, and the only
# ones the bundled nginx gates on its peer (nginx.conf / nginx-server.conf): it
# forwards them from the configured proxy address and strips them from every
# other caller. Any other header would pass through nginx from whoever sent it,
# so naming one is refused rather than trusted.
ALLOWED_HEADERS = frozenset({
    "x-forwarded-email", "x-forwarded-user", "x-forwarded-preferred-username",
})
_MAX_EMAIL_BYTES = 254
_EMAIL = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

# Fixed refusal labels: safe to log and audit, never header content.
REASON_UNTRUSTED_PEER = "untrusted_peer"
REASON_MISSING = "missing_header"
REASON_DUPLICATE = "duplicate_header"
REASON_MALFORMED = "malformed_header"
REASON_MISCONFIGURED = "misconfigured"
REASON_NOT_ALLOW_LISTED = "not_allow_listed"
REASON_ADMIN = "admin_account"
REASON_LOOKUP_FAILED = "lookup_failed"

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


class TrustedHeaderRefused(Exception):
    """The request may not sign in through the trusted header. `reason` is one
    of the fixed REASON_* labels."""

    def __init__(self, reason: str, *, email: Optional[str] = None, peer: Optional[str] = None):
        super().__init__(reason)
        self.reason = reason
        self.email = email
        self.peer = peer


@dataclass(frozen=True)
class TrustedHeaderConfig:
    enabled: bool = False
    header: str = DEFAULT_HEADER.lower()
    networks: Tuple[Network, ...] = ()
    error: Optional[str] = None

    @property
    def usable(self) -> bool:
        """ON, valid and with at least one trusted peer network."""
        return self.enabled and self.error is None and bool(self.networks)


def _parse_networks(raw: str, environ) -> Tuple[Network, ...]:
    """Parse the peer allow-list, refusing every entry that would trust a
    caller who did not come through the authenticating proxy."""
    refused = [
        ("the agent network", _client_ip.AGENT_NETWORK),
        ("the platform network", _client_ip.PLATFORM_NETWORK),
        ("loopback", ipaddress.ip_network("127.0.0.0/8")),
        ("loopback", ipaddress.ip_network("::1/128")),
    ]
    prefix = (environ.get("TRINITY_PROXY_PREFIX", "") or "").strip() or _client_ip.DEFAULT_PROXY_PREFIX
    singles = []
    try:
        singles.append(("the ingress gateway", ipaddress.ip_address(f"{prefix}.1")))
        singles.append(("the bundled cloudflared", ipaddress.ip_address(f"{prefix}.3")))
    except ValueError:
        pass  # client_ip refuses a bad prefix at startup; nothing to add here
    out = []
    for token in re.split(r"[,\s]+", raw.strip()):
        if not token:
            continue
        where = f"{ENV_CIDRS} entry {token!r}"
        if "*" in token:
            raise ValueError(f"{where}: wildcards are not allowed")
        try:
            net = ipaddress.ip_network(token, strict=False)
        except ValueError:
            raise ValueError(f"{where}: not an IP address or CIDR") from None
        if net.prefixlen == 0:
            raise ValueError(f"{where}: a default route trusts every caller")
        for label, bad in refused:
            if bad.version == net.version and net.overlaps(bad):
                raise ValueError(f"{where}: overlaps {label} ({bad})")
        for label, addr in singles:
            if addr.version == net.version and addr in net:
                raise ValueError(f"{where}: contains {label} ({addr})")
        if net not in out:
            out.append(net)
    return tuple(out)


def load_config(environ=None) -> TrustedHeaderConfig:
    """Build the configuration. Never raises: an invalid value yields a config
    with `error` set, which refuses every request (fail closed) without taking
    the rest of the backend down."""
    env = os.environ if environ is None else environ
    enabled = (env.get(ENV_ENABLED, "") or "").strip().lower() in _TRUE
    header = (env.get(ENV_HEADER, "") or "").strip() or DEFAULT_HEADER
    try:
        if not _HEADER_NAME.match(header):
            raise ValueError(f"{ENV_HEADER}={header!r}: not a valid header name")
        if header.lower() not in ALLOWED_HEADERS:
            raise ValueError(
                f"{ENV_HEADER}={header!r}: must be one of the headers the bundled nginx "
                f"gates on its peer ({', '.join(sorted(ALLOWED_HEADERS))})")
        networks = _parse_networks(env.get(ENV_CIDRS, "") or "", env)
        if enabled and not networks:
            raise ValueError(f"{ENV_CIDRS} is empty: no proxy is trusted to assert an identity")
    except ValueError as exc:
        return TrustedHeaderConfig(enabled=enabled, header=header.lower(), error=str(exc))
    return TrustedHeaderConfig(enabled=enabled, header=header.lower(), networks=networks)


_ENV_KEYS = (ENV_ENABLED, ENV_HEADER, ENV_CIDRS, "TRINITY_PROXY_PREFIX")
_cache: dict = {"key": None, "config": None}


def get_config() -> TrustedHeaderConfig:
    """The configuration for the current environment, re-read only when one of
    its variables changes. An invalid configuration is logged once per change."""
    key = tuple(os.environ.get(k) for k in _ENV_KEYS)
    if _cache["key"] != key:
        config = load_config()
        if config.enabled and config.error:
            logger.error("[trusted-header-sso] disabled by invalid configuration: %s", config.error)
        _cache.update(key=key, config=config)
    return _cache["config"]


def socket_peer(request) -> Optional[str]:
    """The request's direct TCP peer as an address literal, or None.

    `ClientAddressMiddleware` may already have replaced `scope["client"]` with
    the client a trusted proxy named in X-Forwarded-For; the socket peer it saw
    is kept under `client_ip.SCOPE_KEY`. Without that record (no middleware, or
    a peer that is not an address) `scope["client"]` is still the socket."""
    scope = getattr(request, "scope", None) or {}
    record = scope.get(_client_ip.SCOPE_KEY)
    if isinstance(record, dict) and record.get("peer"):
        host = record["peer"][0]
    else:
        client = scope.get("client")
        host = client[0] if client else None
    addr = _client_ip.parse_literal(host) if isinstance(host, str) and host else None
    return str(addr) if addr is not None else None


def peer_is_trusted(peer: Optional[str], config: TrustedHeaderConfig) -> bool:
    if not peer:
        return False
    addr = ipaddress.ip_address(peer)
    return any(addr.version == n.version and addr in n for n in config.networks)


def asserted_email(request, config: TrustedHeaderConfig) -> str:
    """The lower-cased email the trusted proxy asserted for this request.

    Raises `TrustedHeaderRefused` when the configuration is unusable, the peer
    is not trusted, or the header is absent, repeated or not one address."""
    peer = socket_peer(request)
    if not config.usable:
        raise TrustedHeaderRefused(REASON_MISCONFIGURED, peer=peer)
    if not peer_is_trusted(peer, config):
        raise TrustedHeaderRefused(REASON_UNTRUSTED_PEER, peer=peer)
    name = config.header.encode("latin-1")
    raw_headers = (getattr(request, "scope", None) or {}).get("headers") or []
    values = [v for k, v in raw_headers if k.lower() == name]
    if not values:
        raise TrustedHeaderRefused(REASON_MISSING, peer=peer)
    if len(values) > 1:
        raise TrustedHeaderRefused(REASON_DUPLICATE, peer=peer)
    raw = values[0]
    if len(raw) > _MAX_EMAIL_BYTES + 8:
        raise TrustedHeaderRefused(REASON_MALFORMED, peer=peer)
    value = raw.decode("latin-1").strip(" \t")
    if not value or len(value) > _MAX_EMAIL_BYTES or not _EMAIL.match(value):
        raise TrustedHeaderRefused(REASON_MALFORMED, peer=peer)
    return value.lower()


def is_fixed_admin_account(user: Optional[dict]) -> bool:
    """The platform's provisioned admin account (`ADMIN_USERNAME`, default
    `admin`). It is never reachable through the trusted header: its password is
    the break-glass path and the header cannot stand in for it. (Other accounts
    may hold the admin role — granted only by an admin, on the allow-list entry
    or in user management, never by anything in the request.)"""
    if not user:
        return False
    username = (user.get("username") or "").strip().lower()
    return username == admin_username().strip().lower()


#: Lowest to highest, as `dependencies.ROLE_HIERARCHY` / `db.email_auth`.
ROLE_ORDER = ("user", "operator", "creator", "admin")


def role_upgrade(current: Optional[str], allow_listed: Optional[str]) -> Optional[str]:
    """The role an existing account moves to at SSO sign-in, or None to keep it.

    The allow-list entry's role (set by an admin) wins only when it is HIGHER
    than the account's current role: SSO never silently demotes, so a role an
    admin raised in user management survives a stale allow-list entry. An
    unknown allow-list role changes nothing."""
    if allow_listed not in ROLE_ORDER:
        return None
    current_rank = ROLE_ORDER.index(current) if current in ROLE_ORDER else -1
    return allow_listed if ROLE_ORDER.index(allow_listed) > current_rank else None
