"""Sign-in for the MCP endpoint: the open-core seam
(abilityai/trinity-enterprise#1752).

A registered module may let a person sign in to ``/mcp`` from an app instead of
pasting an MCP key. The module owns the sign-in itself: its pages, its tokens,
who may have one. This module owns what a token is worth here. With nothing
registered, a sign-in token is an unknown bearer and nothing else changes.

Protocol::

    provider.offer() -> sequence of Address      # where sign-in is offered now
    provider.resolve(token) -> SignIn | None     # whose token this is
    provider.end_for_user(user_id) -> int        # sign-ins it ended
    provider.count_for_user(user_id) -> int      # sign-ins that work; optional

``resolve_principal`` applies, in this order, and stops at the first:

1. no provider, or a damaged or refresh token: 401;
2. the request does not carry the MCP server's internal secret: 401. A token is
   issued for the MCP address, so it is worth nothing at the API by itself;
3. the provider (or the offer) cannot say: 503. A person is not signed out
   because a database blinked;
4. unknown to the provider, another grant than the token names, or for an
   address that is no longer offered: 401;
5. the account is gone or suspended, or its address is blocked in the
   Workspace: 401. A block that cannot be read: 503.

``enforce_routes`` then opens the routes of the token's permissions and no other
(403 ``sign_in_route_not_allowed``), on an agent whose connector is on (the
uniform 404 otherwise). The terms gate and the route's own access check run
after it, as for every credential. Called once, from
``dependencies._resolve_platform_credential``.

``count_chat_turn`` holds a signed-in person's chat to the limits of the
Workspace chat door, on the same keys (``person_chat_limit``): one budget per
person and agent, whichever door a turn came through. The chat route calls it
after the checks above and before anything is claimed or stored.

Addresses come from configuration only. A request's Host chooses among them and
never builds one, so a forged Host cannot make this instance vouch for another.
"""
from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import re
from typing import Any, FrozenSet, List, NamedTuple, Optional, Protocol, Sequence
from urllib.parse import urlsplit

from fastapi import HTTPException, status

from utils.sign_in_token import SIGN_IN_SCOPE, grant_ref, is_sign_in_grant, parse_sign_in_token

logger = logging.getLogger(__name__)

ROUTE_NOT_ALLOWED = "sign_in_route_not_allowed"
NO_ACCESS = "sign_in_no_access"
UNAVAILABLE = "sign_in_unavailable"
CHAT_LIMIT_CODE = "too_many_messages"
RETRY_AFTER_SECONDS = "5"
METADATA_PATH = "/.well-known/oauth-protected-resource"

# Whole paths, one segment for the agent, as the router splits them.
PERMISSION_ROUTES = {
    "agents:use": (
        ("POST", re.compile(r"/api/agents/([^/]+)/chat")),
        ("GET", re.compile(r"/api/agents/([^/]+)/connector/playbooks")),
        ("GET", re.compile(r"/api/agents/([^/]+)/connector/receipt")),
        ("GET", re.compile(r"/api/agents/([^/]+)/connector/result")),
    ),
}

_ADDRESS = re.compile(r"[A-Za-z0-9:/.\[\]_~%-]+")
_BACKEND_PORT = 8000


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Address(NamedTuple):
    """One public address of the MCP endpoint: what a person types in an app,
    and what a token is issued for."""
    resource: str

    @classmethod
    def parse(cls, url: Optional[str]) -> Optional["Address"]:
        """The address in its one spelling, or None when sign-in cannot use it:
        HTTPS only, except on this computer, and it ends with ``/mcp``."""
        if not url or not _ADDRESS.fullmatch(url):
            return None
        try:
            parts = urlsplit(url)
            host, port = (parts.hostname or "").rstrip("."), parts.port
        except ValueError:
            return None
        path = parts.path.rstrip("/")
        secure = parts.scheme == "https"
        if not host or not path.endswith("/mcp") or not (
                secure or (parts.scheme == "http" and _is_loopback(host))):
            return None
        name = f"[{host}]" if ":" in host else host
        if port and port != (443 if secure else 80):
            name = f"{name}:{port}"
        return cls(f"{parts.scheme}://{name}{path}")

    @property
    def host(self) -> str:
        return urlsplit(self.resource).hostname or ""

    @property
    def origin(self) -> str:
        """Where its sign-in pages are: the same address behind a proxy, the
        backend's own port on this computer."""
        parts = urlsplit(self.resource)
        if parts.scheme == "https":
            return f"https://{parts.netloc}"
        return f"http://{f'[{self.host}]' if ':' in self.host else self.host}:{_BACKEND_PORT}"

    @property
    def metadata_url(self) -> str:
        return f"{self.origin}{METADATA_PATH}{urlsplit(self.resource).path}"


class SignIn(NamedTuple):
    """What a token stands for."""
    user_id: int
    grant_id: str
    client_host: str             # the app's host, never a name the app chose
    resource: str
    permissions: FrozenSet[str]


class McpSignInProvider(Protocol):
    def offer(self) -> Sequence[Address]:
        ...

    def resolve(self, token: str) -> Optional[SignIn]:
        ...

    def end_for_user(self, user_id: int) -> int:
        ...

    # Optional: a module from before trinity-enterprise#1753 has no such methods.
    # def count_for_user(self, user_id: int) -> int: ...
    # def available(self) -> bool: ...   # False: present, but not in use here


_provider: Optional[McpSignInProvider] = None
_said: set = set()


def register_provider(provider: McpSignInProvider) -> None:
    """Register the sign-in module. Idempotent (last wins)."""
    global _provider
    _provider = provider
    logger.info("[mcp_sign_in_gate] provider registered: %s", type(provider).__name__)


def clear_provider() -> None:
    """Drop the provider: the edition without the module, and tests."""
    global _provider
    _provider = None
    _said.clear()


def _say_once(message: str) -> None:
    if message not in _said:
        _said.add(message)
        logger.warning("[mcp_sign_in_gate] %s", message)


# --------------------------------------------------------------------------- #
# Where sign-in is offered
# --------------------------------------------------------------------------- #

def main_address() -> Optional[Address]:
    """The instance's main MCP address as configured: the stored one, else the
    web address, else the public chat address, each with ``/mcp``. An https one
    wins over one on this computer. A stored address is never swapped for
    another, because it is the one people type."""
    import config
    from database import db
    from services.settings_service import settings_service

    stored = db.get_setting_value("mcp_external_url")
    if stored:
        return Address.parse(stored)
    found = [a for a in (Address.parse(f"{(origin or '').rstrip('/')}/mcp") for origin in (
        config.FRONTEND_URL, settings_service.get_public_chat_url())) if a]
    return next((a for a in found if a.resource.startswith("https://")), found[0] if found else None)


def offer() -> List[Address]:
    """The addresses that offer sign-in now; empty when it is not offered.
    Raises when the provider cannot say, which is not the same answer."""
    provider = _provider
    if provider is None:
        return []
    addresses = list(provider.offer())
    if not addresses:
        return []
    if not os.getenv("INTERNAL_API_SECRET"):
        _say_once("INTERNAL_API_SECRET is not set, so MCP sign-in is not offered")
        return []
    # A request is matched by host name alone (`offered_at`), so one host name is one address.
    by_host: dict = {}
    for address in addresses:
        by_host.setdefault(address.host, address)
    return list(by_host.values())


def to_share(shown: Optional[str] = None) -> Optional[dict]:
    """What an owner may hand out: the https addresses that offer sign-in now, the
    main one first. An address on this computer is for a local trial, not for
    sharing. None without a module in use, where there is nothing to share or
    explain; ``readable`` False when it cannot be said, or when what is missing is
    not an address. ``opens_browser``: a call without a key to ``shown`` is
    answered with the browser sign-in, decided as at the door, by host name."""
    if _provider is None:
        return None
    try:
        available = getattr(_provider, "available", None)
        if available is not None and not available():
            return None
        offered = offer()
        return {"addresses": [a.resource for a in offered if a.resource.startswith("https://")],
                "readable": bool(os.getenv("INTERNAL_API_SECRET")),
                "opens_browser": bool(shown) and offered_at(urlsplit(shown).netloc) is not None}
    except Exception:  # noqa: BLE001: the rest of the page works without this answer
        logger.exception("[mcp_sign_in_gate] the sign-in offer could not be read")
        return {"addresses": [], "readable": False, "opens_browser": False}


def offered_at(host_header: Optional[str]) -> Optional[Address]:
    """The offered address a request came in on, or None."""
    try:
        host = (urlsplit(f"//{host_header or ''}").hostname or "").rstrip(".")
    except ValueError:
        return None
    if not host or "/" in (host_header or ""):
        return None
    return next((a for a in offer() if a.host == host), None)


# --------------------------------------------------------------------------- #
# What a token is worth
# --------------------------------------------------------------------------- #

def _signed_out() -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                         detail="Could not validate credentials",
                         headers={"WWW-Authenticate": "Bearer"})


def _cannot_say() -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                         detail={"code": UNAVAILABLE, "message": "Sign-in cannot be checked right now"},
                         headers={"Retry-After": RETRY_AFTER_SECONDS})


def _from_mcp_server(request: Any) -> bool:
    secret = os.getenv("INTERNAL_API_SECRET") or ""
    given = request.headers.get("X-Internal-Secret") or ""
    return bool(secret) and hmac.compare_digest(given.encode("utf-8"), secret.encode("utf-8"))


def resolve_principal(request: Any, token: str) -> tuple:
    """``(User, permissions)`` of a sign-in token. 401 or 503 as in the module doc."""
    from database import db
    from models import User

    provider, parsed = _provider, parse_sign_in_token(token)
    if provider is None or parsed is None or parsed.kind != "access" or not _from_mcp_server(request):
        raise _signed_out()
    try:
        signed_in = provider.resolve(token)
        offered = {a.resource for a in offer()} if signed_in else set()
    except Exception as exc:  # noqa: BLE001: the token may be good, so the answer is "try again"
        logger.error("[mcp_sign_in_gate] the provider could not check a token: %s", type(exc).__name__)
        raise _cannot_say() from None
    if not signed_in or signed_in.grant_id != parsed.grant_id or signed_in.resource not in offered:
        raise _signed_out()
    account = db.get_user_by_id(signed_in.user_id)
    if not account or account.get("suspended_at"):
        raise _signed_out()
    # A block is on the address, whatever the account may do elsewhere, as at
    # every door of the Workspace (`client_portal/portal_auth.py`).
    try:
        blocked = _is_blocked(account.get("email"))
    except Exception as exc:  # noqa: BLE001
        logger.error("[mcp_sign_in_gate] a block could not be read: %s", type(exc).__name__)
        raise _cannot_say() from None
    if blocked:
        raise _signed_out()
    return User(id=account["id"], username=account["username"], email=account.get("email"),
                role=account["role"], mcp_scope=SIGN_IN_SCOPE,
                mcp_key_id=grant_ref(signed_in.grant_id), mcp_key_name=signed_in.client_host,
                ), signed_in.permissions


def _is_blocked(email: Optional[str]) -> bool:
    from client_portal import db as portal_db
    return portal_db.is_client_blocked(email or "")


def validate(request: Any, token: str, *, agents: bool = False) -> dict:
    """The answer of ``/api/mcp/validate`` for a sign-in token. ``agents`` adds the
    names of the agents the person may use now, for a tool call that names none;
    the MCP server only offers them, and each call is checked here again. Terms that are due
    read as 401: the app then refreshes, is refused, and opens the sign-in page,
    where they are shown. A 403 would leave it connected to nothing that works."""
    from services import terms_gate

    user, _ = resolve_principal(request, token)
    try:
        terms_gate.enforce(request, user)
    except HTTPException:
        raise _signed_out() from None
    answer = {"valid": True, "key_id": user.mcp_key_id, "user_id": user.username,
              "user_email": user.email, "key_name": user.mcp_key_name, "agent_name": None,
              "scope": SIGN_IN_SCOPE, "user_role": user.role}
    if agents:
        from services import mcp_auth_service
        try:
            answer["agents"] = mcp_auth_service.accessible_agent_names(user.email or "")
        except Exception as exc:  # noqa: BLE001: a shorter list would pick the wrong agent
            logger.error("[mcp_sign_in_gate] a person's agents could not be read: %s", type(exc).__name__)
            raise _cannot_say() from None
    return answer


def is_sign_in_principal(user: Any) -> bool:
    """Is this the principal ``resolve_principal`` made? Both fields, because a
    key's scope column is free text and a key's id can never be a grant."""
    return (getattr(user, "mcp_scope", None) == SIGN_IN_SCOPE
            and is_sign_in_grant(getattr(user, "mcp_key_id", None)))


def enforce_routes(request: Any, username: str, permissions: FrozenSet[str]) -> None:
    """Refuse a route the token's permissions do not open, and an agent whose
    connector is off."""
    from database import db

    method, path = request.method.upper(), request.scope["path"]
    agent = next((match.group(1) for permission in permissions
                  for allowed, pattern in PERMISSION_ROUTES.get(permission, ())
                  if allowed == method and (match := pattern.fullmatch(path))), None)
    if agent is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={
            "code": ROUTE_NOT_ALLOWED,
            "message": "A sign-in from an app may only use the agents its person can use.",
        })
    # Both reads before the branch, so "off" and "not yours" cost the same (#186).
    connector = db.get_connector_config(agent)
    allowed = db.can_user_access_agent(username, agent)
    if not (connector and connector.get("enabled") and allowed):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={
            "code": NO_ACCESS, "message": "Agent not found"})


def count_chat_turn(user: Any, agent_name: str) -> None:
    """Count one chat turn of a person signed in from an app; 429 past either
    limit of the Workspace chat door.

    Every sign-in counts, whatever the account's role: one rule for a person
    through an app. The person is the account's email as the Workspace door
    writes it (lower-case), so the two doors are one budget. An account without
    an email, which the Workspace seats nowhere, counts on a key that no email
    can equal. A principal that is not a sign-in is not counted here.

    The refusal is named (``X-Trinity-Error-Code``): nothing was claimed or
    started, and the MCP server tells the app so. Its answer to a 429 it cannot
    place is "the run may have started"."""
    if not is_sign_in_principal(user):
        return
    from services import person_chat_limit
    from services.chat_execution_service import ERROR_CODE_HEADER

    email = getattr(user, "email", None)
    try:
        person_chat_limit.enforce(email.lower() if email else f"account:{user.id}", agent_name)
    except HTTPException as refused:
        raise HTTPException(
            status_code=refused.status_code, detail=refused.detail,
            headers={**(refused.headers or {}), ERROR_CODE_HEADER: CHAT_LIMIT_CODE}) from None


def end_for_user(user_id: int) -> int:
    """End every sign-in of a person; how many ended. A provider fault raises:
    the caller asked for these to stop working and must not be told they did."""
    return int(_provider.end_for_user(user_id)) if _provider is not None else 0


def count_for_user(user_id: int) -> Optional[int]:
    """How many sign-ins of a person still work; None when the module cannot count."""
    if _provider is None:
        return 0
    count = getattr(_provider, "count_for_user", None)
    return int(count(user_id)) if count else None
