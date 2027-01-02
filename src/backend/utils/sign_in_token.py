"""The text form of an MCP sign-in token, and of a sign-in grant in a run row
(abilityai/trinity-enterprise#1752).

A token is ``trinity_sit_<a|r>_<32 hex: the grant>_<43 characters: the secret>``.
The grant id is readable on purpose: it names the connection, so a live MCP
session can outlast the hourly replacement of its token. It proves nothing. Only
the provider that issued the token can check the secret
(``services/mcp_sign_in_gate.py``).

A run started over a sign-in carries ``signin:<grant>`` where a run started with
an MCP key carries the key's id (``source_mcp_key_id``). A key id is
``secrets.token_urlsafe(16)`` and can never contain ``:``, so ``is_sign_in_grant``
tells the two apart without a lookup. A grant is never an MCP key: nothing may
look it up in the key table or show it as one.

``src/mcp-server/src/sign-in-token.ts`` is the twin. Both read
``tests/fixtures/sign-in-tokens.json``. Pure leaf: standard library only.
"""
from __future__ import annotations

import re
import secrets
from typing import Any, NamedTuple, Optional, Tuple

TOKEN_PREFIX = "trinity_sit_"
GRANT_REF_PREFIX = "signin:"
#: ``User.mcp_scope`` of a signed-in person. In none of the lists that open an
#: operator route (``ADMIN_GATE_SCOPES``, ``PERSON_SCOPES``), and never a key's.
SIGN_IN_SCOPE = "oauth"

_KINDS = {"a": "access", "r": "refresh"}
_LETTERS = {kind: letter for letter, kind in _KINDS.items()}
_GRANT = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"trinity_sit_([ar])_([0-9a-f]{32})_([A-Za-z0-9_-]{43})")


class SignInToken(NamedTuple):
    kind: str       # "access" | "refresh"
    grant_id: str


def looks_like_sign_in_token(value: Any) -> bool:
    """Does this bearer belong to the sign-in branch, whole or damaged?"""
    return isinstance(value, str) and value.startswith(TOKEN_PREFIX)


def parse_sign_in_token(value: Any) -> Optional[SignInToken]:
    """The kind and the grant a token names, or None when it is not a token."""
    match = _TOKEN.fullmatch(value) if isinstance(value, str) else None
    return SignInToken(_KINDS[match.group(1)], match.group(2)) if match else None


def new_grant_id() -> str:
    return secrets.token_hex(16)


def new_sign_in_token(kind: str, grant_id: str) -> str:
    if kind not in _LETTERS or not _GRANT.fullmatch(grant_id):
        raise ValueError("a sign-in token needs a known kind and a grant id")
    return f"{TOKEN_PREFIX}{_LETTERS[kind]}_{grant_id}_{secrets.token_urlsafe(32)}"


def grant_ref(grant_id: str) -> str:
    """The grant as a run row carries it."""
    return f"{GRANT_REF_PREFIX}{grant_id}"


def is_sign_in_grant(value: Any) -> bool:
    """Is this ``source_mcp_key_id`` a sign-in grant, so not an MCP key's id?"""
    return isinstance(value, str) and value.startswith(GRANT_REF_PREFIX)


def split_key_ref(value: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """``(the MCP key's id, the sign-in grant)``: at most one is set."""
    return (None, value) if is_sign_in_grant(value) else (value, None)
