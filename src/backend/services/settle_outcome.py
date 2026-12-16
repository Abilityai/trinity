"""What a Nevermined settle attempt left behind, and whether it may be re-driven (#1408).

The Nevermined settle is Trinity's one capability-confined irreversible rail
(`docs/memory/requirements/security.md` → Confined irreversible rails). The
facilitator charges on every successful ``settle_permissions`` call, so the gate
lives here, in code, and not in the agent's judgment. The agent never sees the
payer's token.

Every attempt ends in exactly one outcome:

* ``settled``     — the facilitator answered success.
* ``failed``      — the facilitator answered at the settle stage and refused.
                    On sandbox this consumes a v3 token's one-time nonce.
* ``not_charged`` — the request never reached the settle stage: the local
                    concurrency gate stayed busy, a raise before the request,
                    or an HTTP 4xx validation refusal whose code is in
                    ``NOT_CHARGED_CODES``. On sandbox
                    ``BCK.X402.0013`` leaves a v3 token usable.
* ``unknown``     — the request may have landed: a local timeout (the HTTP call
                    keeps running in its thread), a network error, an HTTP 5xx,
                    or ``BCK.X402.0059`` on a re-drive.
* ``token_spent`` — ``BCK.X402.0059`` on the first settle of a fresh claim: the
                    payer presented a v3 token that had already been settled.

A v3 access token (``payload.authorization.nonce``) is single-use at the
provider, so it can never be charged twice. A v2 token can. ``0059`` does not
say whether the earlier settle landed: sandbox returns it after a success AND
after a settle-stage failure.

This module is a leaf: stdlib only at import time, the SDK read lazily, so
`paid_turn_service` (which imports none of its collaborators) can use it.
"""
from __future__ import annotations

from typing import Any, Optional

SETTLED = "settled"
FAILED = "failed"
NOT_CHARGED = "not_charged"
UNKNOWN = "unknown"
TOKEN_SPENT = "token_spent"

#: The facilitator's "this single-use token was already settled" code.
TOKEN_ALREADY_USED_CODE = "BCK.X402.0059"

#: Refusal codes sandbox showed leave a v3 token unspent (an HTTP 4xx raised
#: before the settle stage). Any other 4xx may be a settle-stage refusal that
#: charged, so it reads as `unknown`.
NOT_CHARGED_CODES = frozenset({"BCK.X402.0013"})

#: The error a concurrent settle of the same claim reports (effect guard in-flight).
IN_PROGRESS_ERROR = "settlement already in progress"


def outcome_of(result: Any) -> str:
    """The outcome a settle result carries.

    A result without the field (a stored snapshot or a test double from before
    #1408) derives it from ``success``. No result at all means the settle raised
    before reaching the facilitator.
    """
    if result is None:
        return NOT_CHARGED
    outcome = getattr(result, "outcome", None)
    if outcome:
        return outcome
    return SETTLED if getattr(result, "success", False) else FAILED


def classify_exception(exc: BaseException, *, redrive: bool) -> str:
    """The outcome of a settle call that raised after the request was built.

    The HTTP status is read from the chained ``requests.HTTPError``: the SDK
    replaces ``.code`` with the body's ``BCK.*`` code whenever the response
    carries one, so the status survives only on ``__cause__``.
    """
    if getattr(exc, "code", None) == TOKEN_ALREADY_USED_CODE:
        return UNKNOWN if redrive else TOKEN_SPENT
    response = getattr(getattr(exc, "__cause__", None), "response", None)
    status = getattr(response, "status_code", None)
    if (isinstance(status, int) and 400 <= status < 500
            and getattr(exc, "code", None) in NOT_CHARGED_CODES):
        return NOT_CHARGED
    return UNKNOWN


def is_single_use_token(access_token: Optional[str]) -> bool:
    """Whether the payer's token is a v3 token, read from the token itself."""
    if not access_token:
        return False
    try:
        from payments_py.x402.token import is_single_use_access_token
    except ImportError:
        return False
    try:
        return bool(is_single_use_access_token(access_token))
    except Exception:  # noqa: BLE001 — an undecodable token reads as v2
        return False


def redrive_allowed(prior_outcome: Optional[str], access_token: Optional[str]) -> bool:
    """May a client retry re-drive the settle of a delivered, unsettled turn?

    * no recorded outcome (a snapshot from before #1408) → yes, as before;
    * ``not_charged`` → yes, nothing was charged and the token is unspent;
    * ``failed`` → yes for a v2 token; no for a v3 token, whose nonce the
      refusal consumed, so a re-drive could only answer ``0059``;
    * ``unknown`` / ``token_spent`` / ``settled`` → no.
    """
    if prior_outcome is None or prior_outcome == NOT_CHARGED:
        return True
    if prior_outcome == FAILED:
        return not is_single_use_token(access_token)
    return False
