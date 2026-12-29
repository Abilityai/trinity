"""The ONE spelling of a canon role address, ``role:<id>`` (trinity-enterprise#848).

A pure leaf (stdlib only) so ``models.py``, which must not import a service, can
validate a report's or a message's ``to`` with the rule the resolvers use
(trinity-enterprise#1853). ``services.assignment_provider`` and
``services.role_addressing`` re-export these names, never a second copy.
"""
import re
from typing import Any, Optional

#: A canon role id as a gate may name it: the write-time pattern without its
#: anchors, always matched with ``fullmatch`` (``re.match`` + ``$`` accepts a
#: trailing newline). The MCP `set_skill_gate.approver` regex is this literal,
#: case-insensitive.
ROLE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

ROLE_ID_PREFIX = "role:"


def parse_role_id(value: Any) -> Optional[str]:
    """The lower-cased id in a ``role:<id>`` value, or ``None`` for anything
    else (a kind, a bare id, a malformed one). Matched with ``fullmatch`` so a
    trailing newline is not an id; lower-cased because the stored value is the
    gate's identity (`mixed_approvers` compares the string) and canon ids are
    written in either case."""
    if not isinstance(value, str) or not value.startswith(ROLE_ID_PREFIX):
        return None
    raw = value[len(ROLE_ID_PREFIX):]
    return raw.lower() if ROLE_ID_RE.fullmatch(raw) else None
