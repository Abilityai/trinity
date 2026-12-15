"""Operator-queue items in a bound Google Chat space (GCHAT-WEBHOOK).

The seam between the operator queue and Google Chat webhook bindings whose
`notify_min_priority` is set (off by default):

- a new pending item at or above that priority is posted as a card with ONE
  "Answer in Trinity" button deep-linking THAT item (`trinity_links`), with a
  short notification line (no URL: the button carries it), in thread
  `trinity-oq-<id>`;
- when the item ends, a follow-up in the same thread says it was answered,
  resolved or expired, never by whom (#715). No button: nothing is left to answer.

Every entry point is fire-and-forget: a Chat failure is recorded on the
binding (`last_error`) and never reaches the caller, which has already stored
the item. Google's pacing and 429 backoff live in the client; a per-binding
hourly cap here keeps a flood of items from becoming a flood of posts.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

from database import db
from services import google_chat_webhook as client
from services import rate_limiter, trinity_links
from services.google_chat_webhook_binding_service import (
    PRIORITY_RANK,
    GoogleChatWebhookBindingError,
    QuietHoursHeld,
    send,
)

logger = logging.getLogger(__name__)

NOTIFY_PER_BINDING_PER_HOUR = 30
TITLE_MAX = 300

# One queue per space (per event loop): notices for a burst of items post one
# after another instead of racing the client's 1/s pacing, whose bounded wait
# would otherwise drop the later ones.
_space_locks: Dict[Tuple[int, str], asyncio.Lock] = {}


def _space_lock(space: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), space)
    lock = _space_locks.get(key)
    if lock is None:
        lock = _space_locks[key] = asyncio.Lock()
    return lock


def thread_key_for(item_id: str) -> str:
    return f"trinity-oq-{item_id}"


def _rank(priority: Optional[str]) -> int:
    return PRIORITY_RANK.get(str(priority or "medium").lower(), PRIORITY_RANK["medium"])


def _subscribed(agent_name: str, item: Mapping[str, Any]) -> list:
    """Enabled bindings of the item's agent whose threshold the item meets and
    that existed when the item was raised (so a follow-up never opens a thread
    for an item that was never posted)."""
    if not agent_name:
        return []
    out = []
    for hook in db.list_google_chat_webhooks(agent_name):
        threshold = hook.get("notify_min_priority")
        if not hook.get("enabled") or not threshold or hook.get("requires_approval"):
            continue  # an approval binding posts only what a person approved
        if _rank(item.get("priority")) < _rank(threshold):
            continue
        created = item.get("created_at")
        if created and hook.get("created_at") and str(created) < str(hook["created_at"]):
            continue
        out.append(hook)
    return out


def _addressed_to_people(item: Mapping[str, Any]) -> bool:
    return trinity_links._addressed_to_people(item)


async def _post(agent_name: str, hook: dict, text: str, item_id: str, card: Optional[dict],
                priority: Optional[str] = None) -> None:
    check = rate_limiter.check(f"gchat_webhook_notify:{agent_name}:{hook['name']}",
                               NOTIFY_PER_BINDING_PER_HOUR, 3600)
    if not check.allowed:
        logger.info("Google Chat notify cap reached for %s/%s; item %s not posted",
                    agent_name, hook["name"], item_id)
        return
    try:
        async with _space_lock(hook.get("space") or hook["name"]):
            await send(agent_name, hook, text, thread_key=thread_key_for(item_id), card=card,
                       priority=priority)
    except QuietHoursHeld as e:
        # GCHAT-QUIET: the item stands in Trinity's queue; only the Chat notice waits out the window.
        logger.info("Google Chat notify for %s/%s held by quiet hours (opens %s); item %s not posted",
                    agent_name, hook["name"], e.opens_at, item_id)
    except GoogleChatWebhookBindingError as e:
        logger.warning("Google Chat notify for %s/%s failed: %s", agent_name, hook["name"], e.detail)
    except Exception as e:  # noqa: BLE001 — never reaches the queue writer
        logger.warning("Google Chat notify for %s/%s failed (%s)", agent_name, hook["name"], type(e).__name__)
        try:
            await asyncio.to_thread(db.record_google_chat_webhook_error, agent_name, hook["name"],
                                    f"Notify failed ({type(e).__name__})")
        except Exception:  # noqa: BLE001
            pass


async def deliver_raised(item: Mapping[str, Any]) -> None:
    """Post a new pending item to every subscribed binding of its agent."""
    try:
        agent_name = item.get("agent_name") or ""
        item_id = str(item.get("id") or "")
        if not item_id or (item.get("status") or "pending") != "pending":
            return
        hooks = await asyncio.to_thread(_subscribed, agent_name, item)  # #4674: db off the loop
        if not hooks:
            return
        title = (item.get("title") or "An item needs a response").strip()
        if len(title) > TITLE_MAX:
            title = title[:TITLE_MAX - 1].rstrip() + "…"
        kind = str(item.get("type") or "question")
        priority = str(item.get("priority") or "medium")
        lead = f"{agent_name} needs a response ({priority} {kind}): {title}"
        link = trinity_links.operator_item_url(item)
        if link:
            fallback = lead  # the card's button carries the link
        elif _addressed_to_people(item):
            fallback = f"{lead}\n\nAnswer it in Trinity, in your Workspace inbox."
        else:
            fallback = f"{lead}\n\nAnswer it in Trinity under Operations > Needs Response."
        for hook in hooks:
            card = None
            if link:
                card = client.link_card(
                    f"oq-{item_id}", title=title, subtitle=f"{agent_name} · {priority} {kind}",
                    body=hook.get("message_prefix") or None, button_label="Answer in Trinity", url=link)
            await _post(agent_name, hook, fallback, item_id, card, priority)
    except Exception as e:  # noqa: BLE001
        logger.warning("Google Chat notify (raised) skipped (%s)", type(e).__name__)


def _ending_text(disposition: str) -> str:
    # #715: who ended an item never leaves Trinity; the space may hold people
    # who are not Trinity users, so the follow-up names the outcome only.
    if disposition == "answered":
        return "Answered in Trinity."
    if disposition == "expired":
        return "Expired without an answer."
    return "Resolved in Trinity."


async def deliver_ended(disposition: str, rows: Iterable[Mapping[str, Any]]) -> None:
    """Follow up in each ended item's thread. Same subscription rule as raise."""
    try:
        from services.operator_queue_service import is_about_a_person

        text = _ending_text(disposition)
        for row in rows or ():
            item_id = str(row.get("id") or "")
            agent_name = row.get("agent_name") or ""
            # A row about a person (#715) was never posted: no thread to follow up.
            if not item_id or is_about_a_person(row):
                continue
            for hook in await asyncio.to_thread(_subscribed, agent_name, row):
                await _post(agent_name, hook, text, item_id, None, row.get("priority"))
    except Exception as e:  # noqa: BLE001
        logger.warning("Google Chat notify (ended) skipped (%s)", type(e).__name__)


def notify_raised(item: Mapping[str, Any]) -> None:
    """Fire-and-forget hook for the queue writers (ask sink, sync ingest).
    Works from a sync worker thread or the loop (`spawn_on_loop`)."""
    try:
        from services import operator_resume_service
        snapshot = dict(item)
        operator_resume_service.spawn_on_loop(lambda: deliver_raised(snapshot))
    except Exception:  # noqa: BLE001 — the item is stored; it must stand
        logger.warning("Google Chat notify (raised) could not be scheduled", exc_info=True)


def on_ending(event) -> None:
    """Ask-sink ending observer: hops onto the loop, never blocks the ender."""
    try:
        from services import operator_resume_service
        rows = [dict(r) for r in (event.rows or ())]
        disposition = event.disposition
        operator_resume_service.spawn_on_loop(lambda: deliver_ended(disposition, rows))
    except Exception:  # noqa: BLE001
        logger.warning("Google Chat notify (ended) could not be scheduled", exc_info=True)


def register() -> None:
    """Called once at startup (`main.py`), in every worker. Idempotent."""
    from services import ask_service
    ask_service.register_ending_observer(on_ending)
