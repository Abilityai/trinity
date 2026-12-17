"""Portal identity resolution for the Client Portal (#78).

`get_portal_identity` resolves the caller to a single email, accepting EITHER:
  * a portal session token (a verified email, no platform account — the real
    client path), OR
  * a normal platform user (operator preview) → that user's email.

So the roster works both for a signed-in client and for an operator previewing.
The portal token is fenced out of every platform endpoint by OSS
`get_current_user`; only the entitled portal endpoints accept it, via this
dependency.

A blocked client (ent#281) is refused here as well as at sign-in. Both layers
are needed and they fail differently: session revocation is a Redis cutoff and
is best-effort, so with Redis down a blocked client's live token would still
decode. This check reads the durable block row, so the block holds regardless —
it is the layer that makes "blocked" mean blocked.

A deactivated platform account (`users.suspended_at`) is refused by the same
check (trinity-enterprise#1258): its email may also hold a share, and a portal
session knows the email only.
"""
from __future__ import annotations

import logging

from typing import NamedTuple, Optional

from fastapi import Depends, HTTPException, Request, Response

from dependencies import (
    PORTAL_MINT_OTP,
    oauth2_scheme,
    decode_portal_session,
    is_interactive_principal,
    is_person_principal,
    portal_session_is_interactive,
    portal_session_minted_by,
    portal_session_needs_rotation,
    reject_agent_principal,
    renew_portal_session,
    resolve_platform_user_unfloored,
)

logger = logging.getLogger(__name__)



# trinity#3894: the refusal code for a platform account with no email.
ACCOUNT_HAS_NO_EMAIL = "account_has_no_email"

def _reject_if_blocked(email: str) -> None:
    """403 a blocked client. Fail-closed — a lookup failure denies.

    Denying on a DB error costs nothing extra in practice: every portal endpoint
    downstream of this dependency reads the same database (roster scoping at
    minimum), so a DB that cannot answer this question cannot serve the request
    either. It would only turn a 500 into a 403.
    """
    from . import db as portal_db

    try:
        blocked = portal_db.is_client_blocked(email)
    except Exception as exc:  # noqa: BLE001 — a block must not evaporate on error
        logger.error("[#281] block lookup failed for %s; denying: %s", email, exc)
        raise HTTPException(status_code=403, detail="Access has been revoked.")
    if blocked:
        raise HTTPException(status_code=403, detail="Access has been revoked.")
    # trinity-enterprise#1258: the same refusal for a deactivated platform
    # account (`users.suspended_at`, #995). A portal session carries an email
    # and no account, so nothing else on this path reads the column, and a
    # session minted before the suspension would outlive it. Here, because this
    # is the one check every consumer of a portal session already makes (the
    # two below and `routers/terms.py`). Fail-closed inside the helper.
    from .service import email_account_suspended

    if email_account_suspended(email):
        raise HTTPException(status_code=403, detail="Access has been revoked.")


def _is_admin_principal(user) -> bool:
    """Admin by role AND by credential scope (trinity-enterprise#465).

    The same allowlist the admin gates use (`ADMIN_GATE_SCOPES`, #2323): a key
    whose scope is not on it does not inherit its owner's admin role here
    either. Agent keys never reach this line (`reject_agent_principal` above).
    Fails closed on a principal missing either attribute.
    """
    from dependencies import ADMIN_GATE_SCOPES

    if getattr(user, "role", None) != "admin":
        return False
    try:
        scope = user.mcp_scope
    except AttributeError:
        return False
    return scope in ADMIN_GATE_SCOPES


class PortalPrincipal(NamedTuple):
    """Who is asking, and by which credential (ent#357).

    Every route below cared only about the email until the Workspace rename made
    a signed-in PLATFORM user a first-class audience. The roster is built from
    `agent_sharing`, and Trinity refuses to share an agent with its own owner
    ("Cannot share an agent with yourself"), so an owner's roster is *always*
    empty — they reach the surface in one click and land on nothing.

    Widening the roster for everyone would be wrong: an external client must
    keep seeing exactly what was shared with them and nothing else. So the
    principal KIND has to travel with the email, and only the platform path
    unlocks the owned-agents union.
    """
    email: str
    is_platform: bool
    # trinity-enterprise#611: may this principal END an ask? A portal session is
    # a verified person. A platform principal is one only when
    # `is_person_principal` holds: a system-scoped key keeps its read breadth
    # here (#2198) but is not a person, and an answer is recorded as a person's.
    # Defaults False (#3404): a construction that does not say proves nothing.
    is_person: bool = False
    #: trinity-enterprise#465 — whether the platform principal is an instance
    #: admin, for ONE decision: who sees a suggestion that deep-links to agent
    #: configuration. Everywhere else a non-owner admin stays a viewer in the
    #: Workspace (ent#358, `service.portal_owns_agent`). Last field with a
    #: default so every positional construction keeps its meaning; always False
    #: for a portal token, which carries no platform identity.
    is_admin: bool = False
    #: #3404 — may this principal run its OWN gated-skill request without a
    #: second approval? Narrower than `is_person`: a session a `portal_delegate`
    #: key minted is a person for the ask routes (ent#611, unchanged) but the
    #: person never proved themselves to Trinity, so it is False there; True
    #: only for a session minted by the emailed code, or a platform person.
    self_approves: bool = False
    #: #3404 — the credential kind, for the self-approval audit row only (never
    #: an authorization input): `portal_session:<minted_by>`, `platform_session`
    #: or `mcp_key:<scope>`.
    credential: str = "unknown"
    #: trinity-enterprise#959 — the platform USERNAME, for one decision: which
    #: room participant this credential reads as. Rooms seat a platform account
    #: as `user`+username and a Workspace session as `workspace_user`+email
    #: (ent#362) — two identity spaces — so the email alone cannot say which
    #: rooms are the caller's. None for a portal token, which has no username.
    username: str | None = None
    #: trinity-enterprise#1165 — a platform person who signed in INTERACTIVELY
    #: (a JWT session, ``mcp_scope is None``: the predicate behind
    #: ``dependencies.is_interactive_principal``). Every MCP key is False —
    #: user-scoped, system, ops — and so is a portal token. An authorization
    #: input, unlike ``credential``: a company-wide read is offered only here.
    is_interactive: bool = False
    #: trinity-enterprise#1437 — the platform account's ``users`` id, recorded
    #: as the answerer of an ask. None for a portal token: its email was proven
    #: by a code or asserted by a delegate key, never tied to an account here.
    user_id: int | None = None


#: Response header carrying a rotated Workspace session token (ent#375). The
#: client swaps it into storage; a client that ignores it keeps using its current
#: token until the idle window runs out, so rotation degrades to the previous
#: behaviour rather than breaking anything.
SESSION_ROTATION_HEADER = "X-Trinity-Session-Token"


def _maybe_rotate(token: str, response: Response) -> None:
    """Opportunistically slide the session forward (ent#375).

    Best-effort by construction: the request is already authorised, so a failed
    rotation must not affect it. `renew_portal_session` returns None for every
    "do not renew" case — revoked, capped out, revocation store unreadable — and
    the request simply proceeds on the existing token, still valid until its own
    `exp`.

    Placed here rather than in middleware because this is the one point that has
    already established the token IS a portal session and that its owner is not
    blocked. Middleware would have to re-derive both, and would also run on the
    platform-JWT path, which ent#375 deliberately leaves alone.
    """
    try:
        if not portal_session_needs_rotation(token):
            return
        fresh = renew_portal_session(token)
        if fresh:
            response.headers[SESSION_ROTATION_HEADER] = fresh
    except Exception as exc:  # noqa: BLE001 — never fail an authorised request
        logger.warning("[ent#375] session rotation skipped: %s", exc)


def workspace_email_from_request(request: Request) -> Optional[str]:
    """The email of a Workspace session presented as a bearer token, or None.

    For a route that also serves anonymous visitors (an `authorized` shared
    canvas, trinity-enterprise#837): a missing or non-Workspace credential is
    None, never a 401, and the session is not slid. A blocked client is refused
    here as on every other Workspace route.
    """
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    email = decode_portal_session(token.strip())
    if not email:
        return None
    _reject_if_blocked(email)
    return email


async def get_portal_principal(
    request: Request, response: Response, token: str = Depends(oauth2_scheme)
) -> PortalPrincipal:
    """Resolve the caller to (email, is_platform). See `PortalPrincipal`."""
    # Portal session token → the verified email it carries.
    email = decode_portal_session(token)
    if email:
        _reject_if_blocked(email)
        # trinity-enterprise#1107 ruling A(1): a portal session is a Workspace
        # person, and is asked for the terms like every other visit — after
        # the block (a blocked client is refused, not shown terms), before the
        # slide (a refused session is not handed a fresh token). Asked only
        # when the session carries the SPA's `interactive` claim (ruling A: a
        # harness-minted or delegate-minted token is not a visit). The terms
        # routes are marked `@terms_route` and accept this same token, so the
        # refusal can be ended; sign-out is client-side and needs no route.
        from services import terms_gate
        terms_gate.enforce_portal_session(
            request, email, interactive=portal_session_is_interactive(token))
        # Slide the session AFTER the block check, so a blocked client is never
        # handed a fresh token on its way out.
        _maybe_rotate(token, response)
        # #3404: only a session the person's own emailed code minted may
        # self-approve. A token with no `minted_by` predates the claim and
        # cannot be shown to be one, so it is unproven until the next sign-in
        # (its own request is held for approval like anyone's; nothing else
        # about the session changes).
        minted_by = portal_session_minted_by(token)
        return PortalPrincipal(
            email, False, True, False,
            self_approves=minted_by == PORTAL_MINT_OTP,
            credential=f"portal_session:{minted_by or 'unmarked'}",
        )

    # Otherwise a platform principal (operator preview / signed-in user) →
    # resolve their email. The Workspace is where a Workspace-only member
    # belongs, so this door skips the operator floor (ent#837).
    user = await resolve_platform_user_unfloored(request, token)  # raises 401 if the token is invalid

    # #2198 — the Workspace is HUMAN-only for platform principals. An
    # agent-scoped MCP key resolves to its OWNER carrying the owner's role
    # (the ent#293/#297 trap), so without this line any agent's injected
    # TRINITY_MCP_API_KEY reached every portal route as `is_platform=True` for
    # its owner — including agents the calling agent has NO agent_permissions
    # edge to, i.e. a REST path around the MCP layer's agent-to-agent
    # permission matrix, and (new in #2198) a one-call read of the owner's
    # entire cross-agent thread index via GET /sessions. Rejected here, at the
    # dependency, so all current and future portal routes inherit it. The one
    # MCP caller is a person, not an agent: the MCP server's project tools
    # (tools/projects.ts) call the Workspace project routes behind this door
    # with the person's own user-scoped key, which resolves here to that
    # person. An agent key is refused, and neither agent images nor the base
    # image call this surface, so there is no legitimate agent caller to break.
    # `reject_agent_principal`, not the stricter allowlist
    # `reject_non_interactive_principal`, deliberately: this is a *use*
    # surface, so a user's own user-scoped key scripting their own Workspace
    # stays legitimate, and `scope='system'` (trinity-system) keeps platform
    # breadth by design. Connector and portal_delegate keys never get here —
    # `get_current_user` fences both to their own routes.
    reject_agent_principal(user)

    from database import db
    row = db.get_user_by_username(user.username)
    email = (row or {}).get("email") if row else None
    if not email:
        # trinity#3894: the Workspace identifies a person by email (rosters,
        # messages, shares), so an account without one — the built-in `admin`
        # on a default install — cannot be seated. Say how to fix it, and name
        # the case with a code the Workspace renders as that remedy instead of
        # a "Try again" that can never succeed.
        from services.chat_execution_service import ERROR_CODE_HEADER
        raise HTTPException(
            status_code=403,
            detail=("This Trinity account has no email address, and the Workspace identifies people "
                    "by email. Add one under Settings → General (Admin sign-in email), then reload "
                    "the Workspace."),
            headers={ERROR_CODE_HEADER: ACCOUNT_HAS_NO_EMAIL},
        )
    email = email.lower()
    # The operator-preview path is gated too: previewing as a blocked client must
    # show what that client sees, and an operator whose OWN email is blocked has
    # been blocked as a client — the block is on the identity, not on the route.
    _reject_if_blocked(email)
    is_person = is_person_principal(user)
    scope = getattr(user, "mcp_scope", "unknown")
    return PortalPrincipal(
        email, True, is_person, _is_admin_principal(user),
        self_approves=is_person,
        credential="platform_session" if scope is None else f"mcp_key:{scope}",
        username=user.username,
        is_interactive=is_interactive_principal(user),
        user_id=getattr(user, "id", None),
    )


async def get_portal_identity(
    principal: PortalPrincipal = Depends(get_portal_principal),
) -> str:
    """The caller's email, for the routes that need identity and nothing else.

    Kept as the dependency the other 13 routes use, so this change adds a
    capability without touching their signatures or their behaviour.
    """
    return principal.email
