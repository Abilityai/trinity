"""What a Brain Orb search request may carry to an agent's ``search`` hook.

``POST /api/agents/{name}/brain-orb/tool`` is open to everyone an agent is
shared with, and its body goes to ``~/.trinity/brain-orb/search`` — a script the
agent's own repository ships and Trinity has never read. So the body is input
from the least-trusted caller the route admits, handed to code of unknown
quality. This module is the platform's side of that hand-off: the hook receives
``{"query": <plain search text>}`` and, when the caller gave one, a small whole
``limit`` — nothing else the caller sent.

Pure (no I/O, no imports from the app) so the policy is testable on its own.
"""

import json
import unicodedata
from typing import Any, Dict

#: A search query is a phrase, not a document.
MAX_QUERY_CHARS = 512
LIMIT_RANGE = (1, 50)

#: Characters that end or escape a quoted string in a shell, Python or
#: JavaScript source line. The two quotes keep their meaning as the matching
#: typographic mark; the rest have no place in search text and become a space.
_REPLACEMENTS = {
    "'": "’",   # apostrophe → right single quotation mark
    '"': "”",   # quotation mark → right double quotation mark
    "`": " ",
    "\\": " ",
    "$": " ",
}


class InvalidToolRequest(ValueError):
    """The body is not a search request. The message is safe to return."""


def plain_text(value: str, *, max_chars: int) -> str:
    """`value` as plain search text: no control or format characters, no
    character from `_REPLACEMENTS`, no leading dash (a hook that passes the
    text as a command-line argument must not see an option), whitespace
    collapsed, cut at `max_chars`."""
    out = []
    for ch in value:
        if ch in _REPLACEMENTS:
            out.append(_REPLACEMENTS[ch])
        elif unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"):
            out.append(" ")
        else:
            out.append(ch)
    text = " ".join("".join(out).split())
    text = text.lstrip("-‐‑‒–—− ")
    return text[:max_chars].rstrip()


def _limit(value: Any) -> int:
    low, high = LIMIT_RANGE
    if isinstance(value, bool):  # a bool is an int in Python; it is not a count
        return 5
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):  # OverflowError: infinity
        return 5
    return max(low, min(high, number))


def normalise_tool_request(body: bytes) -> bytes:
    """The request body the hook is sent, rebuilt from scratch.

    Only a JSON object with a text `query` (not empty once cleaned) is a search
    request. The hook is sent that query and, when the caller gave a `limit`,
    a whole number inside `LIMIT_RANGE`. Every other field is dropped: a search
    needs nothing else, and nothing can be said about what a hook does with a
    field the platform does not know. Raises `InvalidToolRequest` otherwise."""
    try:
        payload = json.loads(body) if body else None
    except (ValueError, UnicodeDecodeError, RecursionError):  # RecursionError: nested too deep
        raise InvalidToolRequest("The search request must be a JSON object.") from None
    if not isinstance(payload, dict):
        raise InvalidToolRequest("The search request must be a JSON object.")
    query = payload.get("query")
    if not isinstance(query, str):
        raise InvalidToolRequest('The search request needs a text "query".')

    clean: Dict[str, Any] = {"query": plain_text(query, max_chars=MAX_QUERY_CHARS)}
    if not clean["query"]:
        raise InvalidToolRequest('The search request needs a text "query".')
    if "limit" in payload:
        clean["limit"] = _limit(payload["limit"])
    return json.dumps(clean, ensure_ascii=False).encode("utf-8")
