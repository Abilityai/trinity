"""Google Chat + Cloud Pub/Sub REST calls and Chat text helpers (GCHAT-001).

Outbound-only by design: Trinity pulls the Chat app's Pub/Sub subscription and
posts replies over HTTPS, so an install with no inbound internet can still run
a two-way Chat app. Every call takes an OAuth2 bearer token minted by
`services/google_chat_auth.py` and an optional `httpx.AsyncClient` (tests pass
one backed by `httpx.MockTransport`; nothing here reaches the network in tests).

Resource names that end up in a URL path (`spaces/...`, `spaces/.../threads/...`,
`projects/.../subscriptions/...`) are validated against Google's documented
shapes before use, so a crafted name cannot walk the URL path.
"""

from __future__ import annotations

import logging
import re
from typing import List, Optional

import httpx

logger = logging.getLogger(__name__)

PUBSUB_API = "https://pubsub.googleapis.com/v1"
CHAT_API = "https://chat.googleapis.com/v1"

# Chat allows 4,096 characters per text message; leave headroom for the
# continuation marker and formatting.
CHAT_TEXT_LIMIT = 4000
# Pub/Sub returns as soon as messages exist; with none it holds the request
# open for a while. The client timeout bounds one pull.
PULL_TIMEOUT_SECONDS = 30
API_TIMEOUT_SECONDS = 20

_SPACE_RE = re.compile(r"^spaces/[A-Za-z0-9_-]+$")
_THREAD_RE = re.compile(r"^(spaces/[A-Za-z0-9_-]+)/threads/[A-Za-z0-9_.-]+$")
_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_SUB_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._~%+-]{2,254}$")
_SUB_PATH_RE = re.compile(r"^projects/([a-z][a-z0-9-]{4,28}[a-z0-9])/subscriptions/([A-Za-z][A-Za-z0-9._~%+-]{2,254})$")


class GoogleChatApiError(RuntimeError):
    """A Chat or Pub/Sub API call failed. Carries the HTTP status when known."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# Name validation
# ---------------------------------------------------------------------------

def is_valid_space_name(name: Optional[str]) -> bool:
    return bool(name) and bool(_SPACE_RE.match(name)) and ".." not in name


def is_valid_thread_name(thread: Optional[str], space: Optional[str]) -> bool:
    if not thread or ".." in thread:
        return False
    m = _THREAD_RE.match(thread)
    return bool(m) and m.group(1) == space


def normalize_subscription(project_id: str, subscription: str) -> str:
    """Return `projects/<project>/subscriptions/<id>` or raise ValueError.

    Accepts the full path, or a bare subscription id combined with the project.
    """
    sub = (subscription or "").strip()
    project = (project_id or "").strip()
    m = _SUB_PATH_RE.match(sub)
    if m:
        return sub
    if "/" in sub:
        raise ValueError(
            "Subscription must be a subscription id (for example chat-events) or "
            "projects/<project-id>/subscriptions/<id>."
        )
    if not _PROJECT_RE.match(project):
        raise ValueError("Project id must be a Google Cloud project id, for example my-project-123.")
    if not _SUB_ID_RE.match(sub):
        raise ValueError("Subscription id is not a valid Pub/Sub subscription id.")
    return f"projects/{project}/subscriptions/{sub}"


# ---------------------------------------------------------------------------
# HTTP plumbing
# ---------------------------------------------------------------------------

async def _request(method: str, url: str, token: str, *, json_body=None, params=None,
                   client: Optional[httpx.AsyncClient] = None, timeout: float = API_TIMEOUT_SECONDS) -> dict:
    owns = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        resp = await http.request(
            method, url, json=json_body, params=params,
            headers={"Authorization": f"Bearer {token}"},
        )
    except httpx.TimeoutException:
        raise GoogleChatApiError("Google API request timed out") from None
    except httpx.HTTPError as e:
        raise GoogleChatApiError(f"Could not reach the Google API ({e.__class__.__name__})") from None
    finally:
        if owns:
            await http.aclose()
    try:
        body = resp.json() if resp.content else {}
    except ValueError:
        body = {}
    if resp.status_code >= 400:
        err = body.get("error") if isinstance(body, dict) else None
        msg = (err or {}).get("message") if isinstance(err, dict) else None
        raise GoogleChatApiError(
            f"Google API returned {resp.status_code}: {msg or 'no detail'}", status=resp.status_code
        )
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------------------
# Pub/Sub
# ---------------------------------------------------------------------------

async def pull(token: str, subscription: str, max_messages: int = 10,
               client: Optional[httpx.AsyncClient] = None) -> List[dict]:
    """`projects.subscriptions.pull`: the received messages (may be empty)."""
    if not _SUB_PATH_RE.match(subscription or ""):
        raise GoogleChatApiError("invalid subscription name")
    body = await _request(
        "POST", f"{PUBSUB_API}/{subscription}:pull", token,
        json_body={"maxMessages": max_messages}, client=client, timeout=PULL_TIMEOUT_SECONDS,
    )
    return list(body.get("receivedMessages") or [])


async def acknowledge(token: str, subscription: str, ack_ids: List[str],
                      client: Optional[httpx.AsyncClient] = None) -> None:
    """`projects.subscriptions.acknowledge`."""
    if not ack_ids:
        return
    if not _SUB_PATH_RE.match(subscription or ""):
        raise GoogleChatApiError("invalid subscription name")
    await _request("POST", f"{PUBSUB_API}/{subscription}:acknowledge", token,
                   json_body={"ackIds": list(ack_ids)}, client=client)


async def check_subscription_permissions(token: str, subscription: str,
                                        client: Optional[httpx.AsyncClient] = None) -> List[str]:
    """Which of the consume permissions the caller holds on the subscription.

    `testIamPermissions` consumes nothing, so it is safe to run against a live
    subscription that the pull loop is also reading.
    """
    if not _SUB_PATH_RE.match(subscription or ""):
        raise GoogleChatApiError("invalid subscription name")
    body = await _request(
        "POST", f"{PUBSUB_API}/{subscription}:testIamPermissions", token,
        json_body={"permissions": ["pubsub.subscriptions.consume"]}, client=client,
    )
    return list(body.get("permissions") or [])


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------

async def create_message(token: str, space: str, text: str, thread_name: Optional[str] = None,
                         client: Optional[httpx.AsyncClient] = None) -> dict:
    """`spaces.messages.create` as the Chat app. Replies into `thread_name` when given."""
    if not is_valid_space_name(space):
        raise GoogleChatApiError("invalid space name")
    body: dict = {"text": text}
    params = None
    if thread_name:
        if not is_valid_thread_name(thread_name, space):
            raise GoogleChatApiError("thread does not belong to the space")
        body["thread"] = {"name": thread_name}
        params = {"messageReplyOption": "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"}
    return await _request("POST", f"{CHAT_API}/{space}/messages", token,
                          json_body=body, params=params, client=client)


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"(```.*?```)", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"(`[^`\n]+`)")


def _convert_prose(text: str) -> str:
    out_lines = []
    for line in text.split("\n"):
        h = re.match(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$", line)
        if h:
            line = f"**{h.group(1)}**"
        line = re.sub(r"^(\s*)[-*+]\s+", lambda m: f"{m.group(1)}• ", line)
        out_lines.append(line)
    text = "\n".join(out_lines)
    parts = _INLINE_CODE_RE.split(text)
    for i, part in enumerate(parts):
        if i % 2 == 1:
            continue
        part = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", part)
        part = re.sub(r"\*\*(.+?)\*\*", r"*\1*", part)
        part = re.sub(r"__(.+?)__", r"*\1*", part)
        part = re.sub(r"~~(.+?)~~", r"~\1~", part)
        parts[i] = part
    return "".join(parts)


def to_chat_text(markdown: str) -> str:
    """Convert standard markdown to Google Chat's text formatting.

    Chat understands `*bold*`, `_italic_`, `~strike~`, inline and fenced code and
    `<url|label>` links. Headings become bold lines, list bullets become a bullet
    character, and fenced code blocks pass through untouched.
    """
    if not markdown:
        return ""
    chunks = _FENCE_RE.split(markdown)
    return "".join(c if i % 2 == 1 else _convert_prose(c) for i, c in enumerate(chunks))


def split_text(text: str, limit: int = CHAT_TEXT_LIMIT) -> List[str]:
    """Split on paragraph, then line, then hard boundaries; each part <= limit."""
    text = text or ""
    if len(text) <= limit:
        return [text] if text else []
    parts: List[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n\n")
        sep = 2
        if cut <= 0:
            cut = window.rfind("\n")
            sep = 1
        if cut <= 0:
            cut, sep = limit, 0
        parts.append(remaining[:cut].rstrip())
        remaining = remaining[cut + sep:].lstrip("\n")
    if remaining:
        parts.append(remaining)
    return [p for p in parts if p]
