"""Approval-gated Google Chat webhook bindings (GCHAT-APPROVAL).

A binding with `requires_approval` posts nothing on an agent's word. A post to
it is HELD here: the exact final text and card are stored
(`google_chat_webhook_held_posts`) and an operator-queue approval ask is raised
on the posting agent's queue, through the ask sink as a platform (`gate`)
raise, so the agent cannot answer, withdraw or pre-create it. Options are
Approve / Reject; it expires after `ASK_TTL_HOURS`.

The post goes out only when a PERSON approves (the operator respond route is
person-only), exactly once: every status move on the held row is a
compare-and-set (pending -> sending -> sent | failed), so a replayed ending, a
second worker or the reconcile sweep cannot send it twice. Reject, cancel,
dismiss and expiry move it to rejected / expired and nothing is sent. A failed
delivery is recorded (`failed`, the binding's last_error) and never retried
automatically: Google may already have posted it.

Two paths settle a held post, because ask-sink observers run in-process and at
most once: the ending observer (`on_ending`, registered at startup) and
`reconcile()`, which re-reads every open held post's ask. reconcile runs at
startup and before each new hold, so an approval given while the backend was
restarting is delivered on the next start or the next post.

When the binding names an `approval_notice` binding (`<agent>/<webhook>`),
each hold also posts an "Approval needed" card there, with a preview and a
"Review in Trinity" button to the ask. A failed notice never blocks the hold.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

from database import db
from services import google_chat_cards, trinity_links
from services import google_chat_webhook_binding_service as bindings

logger = logging.getLogger(__name__)

REQUEST_PREFIX = "gate-chatpost-"
APPROVE = "Approve"
REJECT = "Reject"
ASK_TTL_HOURS = 24
FOOTER = f"{APPROVE} sends it exactly once, exactly as shown. {REJECT} sends nothing."
_APPROVED = "answered"
_EXPIRED = "expired"


def space_label(webhook_name: str) -> str:
    """`analytics-users` -> `Analytics Users`."""
    return " ".join(w.capitalize() for w in webhook_name.split("-") if w) or webhook_name


def decider(agent_name: str) -> dict:
    """Who decides a held post: the agent's primary (its owner when nobody else
    fills it); when that is nobody (the
    default admin owner has no email), the instance admins' seat. Never nobody:
    an approval addressed to nobody can never be approved. Also the family's
    readdress rule (`to: rule`)."""
    from services import ask_service, role_addressing
    try:
        people = list(role_addressing.resolve_addressee(agent_name, "primary").people)
    except role_addressing.RoleRefused:
        people = []
    if people:
        return {"people": people, "single": people[0] if len(people) == 1 else None,
                "seat": ask_service.PRIMARY_SEAT, "operators_reason": None}
    return {"people": [], "single": None, "seat": ask_service.ADMIN_SEAT,
            "operators_reason": role_addressing.operators_reason(agent_name)}


def _raise(agent_name: str, ask: Mapping[str, Any]) -> dict:
    """The one ask-sink call (a seam the tests replace), addressed by `decider`."""
    from services import ask_service
    from services import operator_queue_service as oqs
    d = decider(agent_name)
    stamps = {oqs._WORKSPACE_DECIDER_SEAT_KEY: d["seat"]}
    if d["operators_reason"]:
        stamps[oqs._WORKSPACE_OPERATORS_REASON_KEY] = d["operators_reason"]
    return ask_service.raise_ask(agent_name, ask, raised_by="gate", channel="gate",
                                 addressees=d["people"], to_role_override="primary", platform_context=stamps)


async def _audit(action: str, held: Mapping[str, Any], *, actor_email: Optional[str] = None, **details) -> None:
    """One audit row per step (held, sent, rejected, expired, failed): ids and enums, never the text."""
    logger.info("[gchat-approval] %s held=%s agent=%s webhook=%s", action, held.get("id"),
                held.get("agent_name"), held.get("webhook_name"))
    try:
        from services.platform_audit_service import AuditEventType, platform_audit_service
        await platform_audit_service.log(
            AuditEventType.PROACTIVE_MESSAGE, f"gchat_post_{action}", "system",
            actor_agent_name=None if actor_email else held.get("agent_name"), actor_email=actor_email,
            target_type="google_chat_webhook", target_id=f"{held.get('agent_name')}/{held.get('webhook_name')}",
            details={"held_id": held.get("id"), "ask_id": held.get("ask_id"), **details})
    except Exception:  # noqa: BLE001 - audit is best effort and never breaks a decision
        logger.warning("[gchat-approval] audit %s not written", action, exc_info=True)


async def hold(agent_name: str, hook: Mapping[str, Any], final_text: str, *, card: Optional[dict],
               thread_key: Optional[str], card_block=None, message: str = "") -> dict:
    """Hold one post for approval; returns the agent's receipt (nothing sent)."""
    await reconcile(agent_name)
    name = hook["name"]
    label = space_label(name)
    # The approver must see the whole post: "exactly as shown" holds only if
    # nothing is cut, so a post too long for the ask is refused, never held.
    preview = google_chat_cards.preview_text(card_block, limit=None) if card_block is not None else final_text
    question = f"{agent_name} wants to post this to {label} ({hook.get('space')}):\n\n{preview}\n\n{FOOTER}"
    from services import operator_queue_service as oqs
    if len(question) > oqs.OPERATOR_QUEUE_QUESTION_MAX:
        from services.google_chat_webhook_binding_service import GoogleChatWebhookBindingError
        raise GoogleChatWebhookBindingError(
            400, "This post is too long to show a person in full for approval; shorten it.")
    request_id = f"{REQUEST_PREFIX}{uuid.uuid4().hex}"
    held = db.create_google_chat_held_post(
        agent_name, name, request_id=request_id, text=final_text,
        card_json=json.dumps(card) if card else None, thread_key=thread_key)
    expires = (datetime.now(timezone.utc) + timedelta(hours=ASK_TTL_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    receipt = _raise(agent_name, {
        "request_id": request_id,
        "type": "approval",
        "priority": "high",
        "title": f"Approve a Google Chat post to {label}",
        "question": question,
        "options": [APPROVE, REJECT],
        "expires_at": expires,
    })
    ask_id = str(receipt.get("id") or "")
    db.set_google_chat_held_post_ask(held["id"], ask_id)
    await _audit("held", {**held, "ask_id": ask_id})
    short = preview if len(preview) <= 900 else preview[:899] + "…"   # the notice card; the ask shows it all
    await _notify(agent_name, hook, label, short, ask_id, expires,
                  test=bool(getattr(card_block, "test", False)))
    return {"sent": False, "held": True, "status": "pending_approval", "webhook": name,
            "space": hook.get("space"), "thread_key": thread_key, "ask_id": ask_id, "held_id": held["id"]}


async def _notify(agent_name: str, hook: Mapping[str, Any], label: str, preview: str, ask_id: str,
                  expires: str, *, test: bool) -> None:
    target = hook.get("approval_notice")
    if not target:
        return
    try:
        notice_agent, notice_name = target.split("/", 1)
        notice_hook = db.get_google_chat_webhook(notice_agent, notice_name)
        if not notice_hook or not notice_hook.get("enabled"):
            logger.info("[gchat-approval] notice binding %s missing or disabled", target)
            return
        ask = db.get_operator_queue_item(ask_id) or {"id": ask_id}
        card = google_chat_cards.render_approval_notice(
            agent_name=agent_name, space_label=label, preview=preview,
            review_url=trinity_links.operator_item_url(ask), expires_at=expires.replace("T", " ").replace("Z", " UTC"),
            test=test)
        await bindings.send(notice_agent, notice_hook,
                            f"Approval needed: {agent_name} wants to post to {label}", card=card,
                            thread_key=f"approval-{ask_id}"[:128] if ask_id else None)
    except Exception as e:  # noqa: BLE001 - the hold stands without its notice
        logger.warning("[gchat-approval] approval notice to %s failed (%s)", target, type(e).__name__)


def _decision(ask: Mapping[str, Any]) -> Optional[str]:
    """'approve' | 'reject' | 'expire' for an ended ask; None while it waits."""
    status = str(ask.get("status") or "")
    if status == "pending" or not status:
        return None
    if status == "expired":
        return "expire"
    # A platform-minted ask is terminal: an answer is recorded "acknowledged".
    if status in ("responded", "acknowledged", "answered") and ask.get("response") == APPROVE:
        return "approve"
    return "reject"


async def _settle(held: Mapping[str, Any], ask: Mapping[str, Any], actor_email: Optional[str]) -> None:
    decision = _decision(ask)
    if decision is None or held.get("status") != "pending":
        return
    if decision == "expire":
        if db.transition_google_chat_held_post(held["id"], "pending", "expired", detail="approval expired"):
            await _audit("expired", held)
        return
    if decision == "reject":
        if db.transition_google_chat_held_post(held["id"], "pending", "rejected",
                                               detail=f"ask {ask.get('status')}", decided_by=actor_email):
            await _audit("rejected", held, actor_email=actor_email)
        return
    if not db.transition_google_chat_held_post(held["id"], "pending", "sending", decided_by=actor_email):
        return  # another writer took it
    hook = db.get_google_chat_webhook(held["agent_name"], held["webhook_name"])
    if not hook:
        db.transition_google_chat_held_post(held["id"], "sending", "failed", detail="binding removed")
        await _audit("failed", held, actor_email=actor_email, reason="binding_removed")
        return
    try:
        resource = await bindings.deliver(held["agent_name"], hook, held["text"], thread_key=held.get("thread_key"),
                                          card=json.loads(held["card_json"]) if held.get("card_json") else None)
    except bindings.GoogleChatWebhookBindingError as e:
        db.transition_google_chat_held_post(held["id"], "sending", "failed", detail=e.detail)
        await _audit("failed", held, actor_email=actor_email, status=e.status_code)
        return
    db.transition_google_chat_held_post(held["id"], "sending", "sent", message_name=str(resource.get("name") or ""))
    await _audit("sent", held, actor_email=actor_email)


async def settle_event(event) -> None:
    """Settle the held posts whose asks this ending ended."""
    for row in event.rows or ():
        request_id = str(row.get("request_id") or "")
        if not request_id.startswith(REQUEST_PREFIX):
            continue
        held = db.get_google_chat_held_post_by_request_id(request_id)
        if held:
            await _settle(held, row, event.actor_email)


async def reconcile(agent_name: Optional[str] = None) -> int:
    """Settle every open held post whose ask has ended; returns how many moved."""
    moved = 0
    for held in db.list_open_google_chat_held_posts(agent_name):
        ask = db.get_operator_queue_item(held["ask_id"]) if held.get("ask_id") else None
        if ask and _decision(ask) is not None:
            await _settle(held, ask, ask.get("responded_by_email"))
            moved += 1
    return moved


def on_ending(event) -> None:
    """Ask-sink ending observer: hops onto the loop, never blocks the ender."""
    if not any(str(r.get("request_id") or "").startswith(REQUEST_PREFIX) for r in (event.rows or ())):
        return
    try:
        from services import operator_resume_service
        operator_resume_service.spawn_on_loop(lambda: settle_event(event))
    except Exception:  # noqa: BLE001 - reconcile picks it up
        logger.warning("[gchat-approval] settle could not be scheduled", exc_info=True)


def register() -> None:
    """Called once at startup (`main.py`), in every worker. Idempotent."""
    from services import ask_service
    ask_service.register_ending_observer(on_ending)
    ask_service.register_readdress_resolver(REQUEST_PREFIX, decider)
