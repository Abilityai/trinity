"""What a Brain Orb search request may carry to an agent's ``search`` hook.

``POST /api/agents/{name}/brain-orb/tool`` is open to everyone an agent is
shared with, and its body goes to ``~/.trinity/brain-orb/search`` — a script the
agent's own repository ships and Trinity has never read. So the body is input
from the least-trusted caller the route admits, handed to code of unknown
quality. This module is the platform's side of that hand-off: the hook receives
a small, flat JSON object whose text is plain search text and nothing else.

Pure (no I/O, no imports from the app) so the policy is testable on its own.
"""

import json
import unicodedata
from typing import Any, Dict

#: A search query is a phrase, not a document.
MAX_QUERY_CHARS = 512
#: Any other text field a hook reads (a mode name, a note id) is shorter still.
MAX_FIELD_CHARS = 256
MAX_FIELDS = 16
MAX_KEY_CHARS = 64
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

    Only a JSON object with a text `query` (not empty once cleaned) is a search request. Every other
    top-level text field is cleaned the same way; numbers, booleans and null
    pass; nested values are dropped, because nothing can be said about what a
    hook does with them. Raises `InvalidToolRequest` otherwise."""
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
    for key, value in payload.items():
        if key == "query" or len(clean) >= MAX_FIELDS:
            continue
        if not isinstance(key, str) or not key.isidentifier() or len(key) > MAX_KEY_CHARS:
            continue
        if key == "limit":
            clean[key] = _limit(value)
        elif isinstance(value, str):
            clean[key] = plain_text(value, max_chars=MAX_FIELD_CHARS)
        elif value is None or isinstance(value, bool):
            clean[key] = value
        elif isinstance(value, (int, float)) and value == value and abs(value) != float("inf"):
            clean[key] = value
    return json.dumps(clean, ensure_ascii=False).encode("utf-8")
