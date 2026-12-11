"""Google Chat incoming-webhook bindings and the agent post path (GCHAT-WEBHOOK).

A binding is a NAMED Google Chat incoming webhook on one agent. The channel is
one-way: the agent (or the operator-queue notifier) posts into the space, and
replies in Chat never reach Trinity. Rules this service owns:

- the URL is a credential: validated by `google_chat_webhook.parse_webhook_url`
  (https://chat.googleapis.com/v1/spaces/... only, the SSRF guard), stored
  envelope-encrypted, and shown only masked; error details never echo it;
- every post carries the binding's optional message prefix;
- a post that needs a person (`answer_item_id`) is a card with ONE "Answer in
  Trinity" button deep-linking that operator-queue item (built from
  FRONTEND_URL by `trinity_links`); the short line rides as the card's
  notification text, without the URL (the button carries it, and Chat would
  otherwise show it twice);
  an informational post has no answer button, but may link its run;
- Google's 1 msg/s per-space pacing and 429 backoff live in the client; here a
  persistent 429 becomes 429 with Retry-After, any other failure a 502 whose
  body carries the HTTP status only;
- a binding with `quiet_hours` (GCHAT-QUIET, `google_chat_quiet_hours`) refuses
  a post below its bypass priority outside its posting window with
  `QuietHoursHeld` (409 `held_quiet_hours`, the time the window opens); the
  caller holds the post and sends it then. Agent posts, Test, operator-queue
  notices and approval notices all pass through `send`, so all follow it; an
  approved held post (`deliver`) was released by a person and does not.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

from database import db
from services import google_chat_webhook as client
from services import google_chat_cards, rate_limiter, trinity_links
from services import google_chat_quiet_hours as quiet

logger = logging.getLogger(__name__)

MAX_WEBHOOKS_PER_AGENT = 10
MESSAGE_MAX = 4000
# last_error after a post Google accepted only without its thread (the client retried unthreaded).
THREAD_REFUSED_NOTE = "Posted without a thread: Google Chat refused threading (HTTP 403)"
PREFIX_MAX = 100
PRIORITIES = ("low", "medium", "high", "critical")
PRIORITY_RANK = {p: i for i, p in enumerate(PRIORITIES)}
TEST_MESSAGE = ("This is a test message from Trinity to check this webhook. "
                "Please ignore it; no action is needed.")

# Proactive-send caps, the same order as the group-message caps.
AGENT_POSTS_PER_HOUR = 100
BINDING_POSTS_PER_MINUTE = 20

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


class GoogleChatWebhookBindingError(Exception):
    def __init__(self, status_code: int, detail: str, headers: Optional[dict] = None):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = headers


class QuietHoursHeld(GoogleChatWebhookBindingError):
    """Not posted: the binding is in quiet hours and the post is below its bypass.
    Nothing reached Google and nothing is recorded on the binding."""

    code = "held_quiet_hours"

    def __init__(self, name: str, cfg: dict, opens_at, *, now=None):
        self.webhook = name
        self.quiet_hours = cfg
        self.opens_at = opens_at
        now = now or quiet._now()
        self.retry_after_seconds = max(1, int(-(-(opens_at - now).total_seconds() // 1)))
        super().__init__(
            409,
            f"Not posted: Google Chat webhook '{name}' is in quiet hours. Posts go out "
            f"{quiet.describe(cfg)}; {cfg['bypass_min_priority']} priority goes at any time. "
            f"The window opens at {quiet.iso(opens_at)}. Hold the post and send it then.",
            {"Retry-After": str(self.retry_after_seconds), "X-Trinity-Error-Code": self.code},
        )

    def body(self) -> dict:
        return {"code": self.code, "message": self.detail, "webhook": self.webhook,
                "opens_at": quiet.iso(self.opens_at), "retry_after_seconds": self.retry_after_seconds,
                "quiet_hours": self.quiet_hours}


def _err(status: int, detail: str, headers: Optional[dict] = None) -> GoogleChatWebhookBindingError:
    return GoogleChatWebhookBindingError(status, detail, headers)


def _check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise _err(400, "Webhook name must be 1-40 lowercase letters, digits or hyphens, starting with a letter or digit.")
    return name


def _check_prefix(prefix: Optional[str]) -> Optional[str]:
    if prefix is None:
        return None
    prefix = prefix.strip()
    if "\n" in prefix or "\r" in prefix:
        raise _err(400, "Message prefix must be one line.")
    if len(prefix) > PREFIX_MAX:
        raise _err(400, f"Message prefix must be at most {PREFIX_MAX} characters.")
    return prefix


def _check_priority(priority: Optional[str]) -> Optional[str]:
    if priority is None:
        return None
    priority = priority.strip().lower()
    if priority and priority not in PRIORITY_RANK:
        raise _err(400, "Notify priority must be one of low, medium, high, critical, or empty (off).")
    return priority


def _check_quiet_hours(value) -> Optional[dict]:
    """None keeps the setting; {} clears it (returned as {}); else the validated window."""
    if value is None:
        return None
    try:
        return quiet.normalize(value) or {}
    except quiet.QuietHoursError as e:
        raise _err(400, str(e)) from None


def _check_post_priority(priority: Optional[str]) -> Optional[str]:
    if priority is None:
        return None
    p = str(priority).strip().lower()
    if p not in PRIORITY_RANK:
        raise _err(400, "priority must be one of low, medium, high, critical.")
    return p


def hold_if_quiet(hook: dict, priority: Optional[str]) -> None:
    """Raise QuietHoursHeld when this binding may not post a `priority` post now."""
    cfg = hook.get("quiet_hours")
    if not cfg:
        return
    now = quiet._now()
    opens_at = quiet.hold_until(cfg, priority, now)
    if opens_at is not None:
        raise QuietHoursHeld(hook["name"], cfg, opens_at, now=now)


def _quiet_state(hook: dict) -> dict:
    cfg = hook.get("quiet_hours")
    if not cfg:
        return {"quiet_hours": None, "quiet_now": False, "opens_at": None}
    now = quiet._now()
    closed = not quiet.is_open(cfg, now)
    return {"quiet_hours": cfg, "quiet_now": closed, "opens_at": quiet.iso(quiet.next_open(cfg, now)) if closed else None}


def labelled(prefix: Optional[str], text: str) -> str:
    """The binding's prefix, a space, then the text (no prefix: the text)."""
    return f"{prefix} {text}" if prefix else text


_NOTICE_RE = re.compile(r"^([a-z0-9][a-z0-9-]{0,63})/([a-z0-9][a-z0-9-]{0,39})$")


def _check_notice(agent_name: str, name: str, notice: Optional[str], may_use_source=None) -> Optional[str]:
    """`<agent>/<binding>` that gets the "Approval needed" card, "" to clear, None to keep.
    A binding on another agent posts into that agent's space, so the person must
    own it (`may_use_source`); unknown and not-owned read alike."""
    if notice is None:
        return None
    notice = notice.strip()
    if not notice:
        return ""
    m = _NOTICE_RE.match(notice)
    if not m:
        raise _err(400, "Approval notice must name another binding as <agent>/<webhook>.")
    if (m.group(1), m.group(2)) == (agent_name, name):
        raise _err(400, "Approval notices cannot go to the binding that needs the approval.")
    other = m.group(1) != agent_name
    if (other and not (may_use_source is not None and may_use_source(m.group(1)))) \
            or not db.get_google_chat_webhook(m.group(1), m.group(2)):
        raise _err(400, "Approval notice binding not found.")
    return notice


def _copied_url(agent_name: str, name: str, ref: str, may_use_source) -> str:
    """The stored URL of another binding the person owns, read server-side so it
    never passes through their hands. Unknown and not-owned answer alike (404)."""
    m = _NOTICE_RE.match((ref or "").strip())
    if not m:
        raise _err(400, "copy_url_from must name a binding as <agent>/<webhook>.")
    src_agent, src_name = m.group(1), m.group(2)
    if (src_agent, src_name) == (agent_name, name):
        raise _err(400, "A binding cannot copy its own URL.")
    url = None
    if may_use_source is not None and may_use_source(src_agent):
        url = db.get_google_chat_webhook_url(src_agent, src_name)
    if not url:
        raise _err(404, "Source Google Chat webhook not found.")
    return url


def _public(hook: dict) -> dict:
    return {
        "name": hook["name"],
        "space": hook["space"],
        "masked_url": client.mask(hook["space"], hook.get("token_hint")),
        "message_prefix": hook.get("message_prefix") or "",
        "notify_min_priority": hook.get("notify_min_priority"),
        "requires_approval": bool(hook.get("requires_approval")),
        "approval_notice": hook.get("approval_notice"),
        "quiet_hours": hook.get("quiet_hours"),
        "enabled": bool(hook.get("enabled")),
        "last_error": hook.get("last_error"),
        "last_posted_at": hook.get("last_posted_at"),
        "created_at": hook.get("created_at"),
        "updated_at": hook.get("updated_at"),
    }


def describe(agent_name: str) -> dict:
    return {"webhooks": [_public(h) for h in db.list_google_chat_webhooks(agent_name)]}


def list_targets(agent_name: str) -> dict:
    """What an agent may post to: enabled bindings, names and spaces only."""
    hooks = [h for h in db.list_google_chat_webhooks(agent_name) if h.get("enabled")]
    return {
        "count": len(hooks),
        "webhooks": [{"name": h["name"], "space": h["space"], "message_prefix": h.get("message_prefix") or "",
                      "requires_approval": bool(h.get("requires_approval")), **_quiet_state(h)}
                     for h in hooks],
    }


def set_webhook(agent_name: str, name: str, webhook_url: Optional[str] = None,
                message_prefix: Optional[str] = None, enabled: Optional[bool] = None,
                notify_min_priority: Optional[str] = None, requires_approval: Optional[bool] = None,
                approval_notice: Optional[str] = None, copy_url_from: Optional[str] = None,
                may_use_source=None, quiet_hours: Optional[dict] = None) -> dict:
    """Create a binding (needs `webhook_url`), replace its URL, or change its
    settings. Returns `describe(agent_name)`.

    `copy_url_from` (`<agent>/<webhook>`) takes the URL of another binding
    instead of `webhook_url`, read server-side; `may_use_source(agent)` is the
    caller's ownership check on the source agent (absent: refused).

    `requires_approval` (GCHAT-APPROVAL) holds every post for a person's
    approval; `approval_notice` names the binding (`<agent>/<webhook>`) that
    gets an "Approval needed" card for each held post. Both are grants, set
    only through the person-only PUT route.

    `quiet_hours` (GCHAT-QUIET) `{timezone, days, start, end, bypass_min_priority}`
    limits when posts below the bypass go out; `{}` clears it, None keeps it."""
    _check_name(name)
    quiet_cfg = _check_quiet_hours(quiet_hours)
    prefix = _check_prefix(message_prefix)
    priority = _check_priority(notify_min_priority)
    notice = _check_notice(agent_name, name, approval_notice, may_use_source)
    existing = db.get_google_chat_webhook(agent_name, name)
    if copy_url_from:
        if webhook_url:
            raise _err(400, "Give either webhook_url or copy_url_from, not both.")
        webhook_url = _copied_url(agent_name, name, copy_url_from, may_use_source)

    if webhook_url:
        try:
            parsed = client.parse_webhook_url(webhook_url)
        except client.WebhookUrlError as e:
            # The parser's messages name the rule, never the submitted value.
            raise _err(400, str(e)) from None
        if not existing and len(db.list_google_chat_webhooks(agent_name)) >= MAX_WEBHOOKS_PER_AGENT:
            raise _err(400, f"An agent can have at most {MAX_WEBHOOKS_PER_AGENT} Google Chat webhooks.")
        db.create_google_chat_webhook(
            agent_name, name, webhook_url=parsed.url, space=parsed.space, token_hint=parsed.token_hint,
            message_prefix=prefix if prefix is not None else (existing or {}).get("message_prefix", ""),
            notify_min_priority=priority if priority is not None else (existing or {}).get("notify_min_priority"),
        )
        if enabled is not None or requires_approval is not None or notice is not None or quiet_cfg is not None:
            db.update_google_chat_webhook(agent_name, name, enabled=enabled, requires_approval=requires_approval,
                                          approval_notice=notice, quiet_hours=quiet_cfg)
        logger.info("Google Chat webhook %s/%s bound to %s", agent_name, name, parsed.space)
    else:
        if not existing:
            raise _err(400, "A new Google Chat webhook needs its webhook URL.")
        db.update_google_chat_webhook(agent_name, name, message_prefix=prefix, enabled=enabled,
                                      notify_min_priority=priority, requires_approval=requires_approval,
                                      approval_notice=notice, quiet_hours=quiet_cfg)
    if requires_approval is not None:
        logger.info("Google Chat webhook %s/%s requires_approval=%s", agent_name, name, bool(requires_approval))
    if quiet_cfg is not None:
        logger.info("Google Chat webhook %s/%s quiet_hours=%s", agent_name, name, quiet_cfg or "off")
    return describe(agent_name)


def delete_webhook(agent_name: str, name: str) -> dict:
    if not db.delete_google_chat_webhook(agent_name, name):
        raise _err(404, "Google Chat webhook not found.")
    logger.info("Google Chat webhook %s/%s removed", agent_name, name)
    return describe(agent_name)


async def send(agent_name: str, hook: dict, text: str, *, thread_key: Optional[str] = None,
               card: Optional[dict] = None, priority: Optional[str] = None) -> dict:
    """Post through one binding (prefix applied here), with bookkeeping.

    A binding with `requires_approval` refuses with 409: its posts go only
    through `google_chat_webhook_approval` after a person approves them.
    A binding in quiet hours refuses a post below its bypass priority with
    QuietHoursHeld (409, held_quiet_hours); no priority counts as below.

    Raises GoogleChatWebhookBindingError: 429 (+Retry-After) on a persistent
    rate limit, 502 with the HTTP status only on any other failure."""
    if hook.get("requires_approval"):
        raise _err(409, "This Google Chat webhook requires approval: posts wait for a person in Trinity, "
                        "and Test is off.")
    hold_if_quiet(hook, priority)
    return await deliver(agent_name, hook, labelled(hook.get("message_prefix"), text),
                         thread_key=thread_key, card=card)


async def deliver(agent_name: str, hook: dict, final: str, *, thread_key: Optional[str] = None,
                  card: Optional[dict] = None) -> dict:
    """Post the FINAL text (prefix already applied) through one binding, with
    bookkeeping. No approval gate: callers are `send` and an approved held post."""
    name = hook["name"]
    if len(final) > client.TEXT_LIMIT:
        raise _err(400, f"The message is longer than Google Chat accepts ({client.TEXT_LIMIT} characters).")
    # #4674: every db call in this async path hops off the event loop.
    url = await asyncio.to_thread(db.get_google_chat_webhook_url, agent_name, name)
    if not url:
        raise _err(502, "The stored webhook URL could not be read; set it again.")
    try:
        resource = await client.post_message(url, final, thread_key=thread_key, card=card)
    except client.GoogleChatWebhookRateLimited as e:
        await asyncio.to_thread(db.record_google_chat_webhook_error, agent_name, name,
                                "Rate limited by Google Chat (HTTP 429)")
        raise _err(429, "Google Chat is rate limiting this space; try again shortly.",
                   {"Retry-After": str(e.retry_after)}) from None
    except client.GoogleChatWebhookError as e:
        # #4284: the 502 answer is fixed words (plus Google's HTTP status when it
        # answered), never exception text. The client's messages carry no URL or
        # token, so the binding's last_error and the log line keep the reason.
        logger.warning("[google-chat-webhook] post for %s/%s failed: %s (status=%s, reason=%s)",
                       agent_name, name, e, e.status, e.reason)
        if e.status:
            detail = f"Google Chat refused the message (HTTP {e.status})"
            reason = detail
        else:
            detail = "Could not deliver the message to Google Chat; details in backend logs."
            reason = str(e)
        await asyncio.to_thread(db.record_google_chat_webhook_error, agent_name, name, reason)
        raise _err(502, detail) from None
    await asyncio.to_thread(db.record_google_chat_webhook_posted, agent_name, name)
    if (resource or {}).get("thread_refused"):
        await asyncio.to_thread(db.record_google_chat_webhook_error, agent_name, name, THREAD_REFUSED_NOTE)
    return resource or {}


async def test_webhook(agent_name: str, name: str) -> dict:
    hook = await asyncio.to_thread(db.get_google_chat_webhook, agent_name, name)
    if not hook:
        raise _err(404, "Google Chat webhook not found.")
    await send(agent_name, hook, TEST_MESSAGE)
    return {"ok": True, "space": hook["space"]}


def _answer_item(agent_name: str, item_id: str) -> dict:
    """The agent's own pending row a post may deep-link (sync: called through
    `asyncio.to_thread`). Another agent's row and a row about a person (#715)
    are one uniform 404: only this agent's own asks get a Chat card."""
    from services.operator_queue_service import is_about_a_person

    item = db.get_operator_queue_item(item_id)
    if not item or item.get("agent_name") != agent_name or is_about_a_person(item):
        raise _err(404, "Operator-queue item not found for this agent.")
    if item.get("status") != "pending":
        raise _err(409, "That operator-queue item is no longer waiting for an answer.")
    return item


def _check_card_links(card) -> None:
    """A card's buttons, and a row's own button (OPS-001-LINK), may only open
    pages of this Trinity (FRONTEND_URL)."""
    urls = [link.url for link in card.links] + [item.url for item in card.items if item.url]
    if not urls:
        return
    base = trinity_links.base_url()
    if not base:
        raise _err(400, "Card links need FRONTEND_URL to be set on this Trinity.")
    for url in urls:
        if url != base and not url.startswith(base + "/") and not url.startswith(base + "?"):
            raise _err(400, "Card links must point into this Trinity (under FRONTEND_URL).")


async def post_agent_message(agent_name: str, name: str, *, message: str, thread_key: Optional[str] = None,
                             answer_item_id: Optional[str] = None,
                             run_execution_id: Optional[str] = None, card=None,
                             priority: Optional[str] = None) -> dict:
    """The agent-facing post: text, optional thread, optional deep link or structured card.

    With `card` (a GoogleChatCard) the post is that card rendered to
    cardsV2, and `message` is the short notification text that rides with it.

    `priority` (low | medium | high | critical; none counts as below every
    bypass) decides whether the post may go out in the binding's quiet hours."""
    priority = _check_post_priority(priority)
    text = (message or "").strip()
    if not text:
        raise _err(400, "Message is empty.")
    if len(text) > MESSAGE_MAX:
        raise _err(400, f"Message must be at most {MESSAGE_MAX} characters.")
    body = text
    if thread_key is not None and not client.is_valid_thread_key(thread_key):
        raise _err(400, "thread_key must be 1-128 letters, digits or . _ : @ -")
    hook = await asyncio.to_thread(db.get_google_chat_webhook, agent_name, name)
    if not hook or not hook.get("enabled"):
        raise _err(404, "No enabled Google Chat webhook with that name on this agent.")
    if not hook.get("requires_approval"):
        hold_if_quiet(hook, priority)   # before the caps: a held post spends no budget

    card_block, card = card, None
    if card_block is not None:
        if answer_item_id or run_execution_id:
            raise _err(400, "A card carries its own links; send it without answer_item_id or run_execution_id.")
        _check_card_links(card_block)
        card = google_chat_cards.render(card_block)
    elif answer_item_id:
        item = await asyncio.to_thread(_answer_item, agent_name, answer_item_id)
        link = trinity_links.operator_item_url(item)
        if link:
            card = client.link_card(f"oq-{item['id']}", title=item.get("title") or "Needs your answer",
                                    subtitle=f"{agent_name} is waiting", body=labelled(hook.get("message_prefix"), (message or "").strip()),
                                    button_label="Answer in Trinity", url=link)
        else:
            text = f"{text}\n\nAnswer it in Trinity under Operations > Needs Response."
    elif run_execution_id:
        link = trinity_links.execution_url(agent_name, run_execution_id)
        if link:
            card = client.link_card(f"run-{run_execution_id}", title=agent_name, subtitle="Run update",
                                    body=labelled(hook.get("message_prefix"), (message or "").strip()),
                                    button_label="Open in Trinity", url=link)

    # Google's cap is on what is SENT: the prefix and the link count too, so
    # check the final text (a 400 from Chat would surface as a 502).
    room = client.TEXT_LIMIT - (len(labelled(hook.get("message_prefix"), text)) - len(body))
    if len(body) > room:
        raise _err(400, f"Message must be at most {room} characters with this webhook's prefix and link.")

    rate_limiter.enforce(f"gchat_webhook_post:{agent_name}", AGENT_POSTS_PER_HOUR, 3600,
                         detail="Google Chat post limit for this agent reached.")
    rate_limiter.enforce(f"gchat_webhook_post:{agent_name}:{name}", BINDING_POSTS_PER_MINUTE, 60,
                         detail="Google Chat post limit for this webhook reached.")
    if hook.get("requires_approval"):
        from services import google_chat_webhook_approval
        return await google_chat_webhook_approval.hold(
            agent_name, hook, labelled(hook.get("message_prefix"), text), card=card, thread_key=thread_key,
            card_block=card_block, message=body)
    resource = await send(agent_name, hook, text, thread_key=thread_key, card=card, priority=priority)
    return {
        "sent": True,
        "webhook": name,
        "space": hook["space"],
        "thread_key": thread_key,
        "message_name": resource.get("name"),
        "thread_name": (resource.get("thread") or {}).get("name"),
        "thread_refused": bool(resource.get("thread_refused")),
    }
