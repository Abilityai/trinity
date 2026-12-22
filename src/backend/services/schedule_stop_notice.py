"""Tell a schedule's creator that someone else switched it off or deleted it
(abilityai/trinity-enterprise#1627).

Two channels. The router hands `tell_creator` to FastAPI's background tasks,
so both run after the response is sent, and neither can fail the action:

* a notification on the agent (category `schedule`), which everyone with
  access to the agent sees, the creator included while they keep that access.
  It is not broadcast: `/ws` is unfiltered (#918), and the bell polls;
* a mail to the creator's own account address, only when this install's own
  provider can send. It is never relayed (the relay words a fixed set of
  kinds), and a suspended account gets none.

Who acted is named by role only ("The agent's owner", "An admin", "The
agent"), never by name: a username is often an email address, and the
notification is read by everyone the agent is shared with. The schedule's name
is untrusted text, bounded like the turn-tier answer bounds it, and kept out
of the mail subject.

At most `NOTICE_LIMIT` notices per schedule per `NOTICE_WINDOW_SECONDS`, so
switching a schedule off and on cannot flood its creator. Past the limit the
action still happens and is still an audit row.

A creator who can no longer open the agent is told nothing, by neither
channel (trinity-enterprise#1623): a mail would tell a person outside the
agent about it, and the notification is the agent's, read only by people who
can open it. An access read that fails tells nobody either.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

DISABLED = "disabled"
DELETED = "deleted"

OWNER = "The agent's owner"
ADMIN = "An admin"
AGENT = "The agent"

NAME_MAX = 120
NOTICE_LIMIT = 5
NOTICE_WINDOW_SECONDS = 3600
SEND_TIMEOUT_SECONDS = 30.0

_TEXT = {
    DISABLED: {
        "title": "Schedule “{name}” was disabled",
        "notice": ("{actor} disabled it, so it no longer runs. The person who created it can "
                   "enable it again on the Schedules tab."),
        "subject": "Your schedule was disabled",
        "mail": ("{actor} disabled your schedule “{name}” on the agent {agent}. It no longer "
                 "runs. You can enable it again on the agent's Schedules tab."),
    },
    DELETED: {
        "title": "Schedule “{name}” was deleted",
        "notice": ("{actor} deleted it, so it no longer runs. If this was a mistake, an admin "
                   "can restore it for a limited time."),
        "subject": "Your schedule was deleted",
        "mail": ("{actor} deleted your schedule “{name}” on the agent {agent}. It no longer "
                 "runs. If this was a mistake, an admin can restore it for a limited time."),
    },
}


def actor_words(db, agent_name: str, *, is_person: bool, username: Optional[str],
                is_admin: bool) -> str:
    """Who acted, by role. An admin who owns the agent is its owner. `is_admin`
    is `dependencies.is_fleet_admin`, never a role compare: an agent key
    carries its owner's role (trinity-enterprise#872)."""
    if not is_person:
        return AGENT
    owner = db.get_agent_owner(agent_name)
    if owner and username and owner.get("owner_username") == username:
        return OWNER
    if is_admin:
        return ADMIN
    return OWNER


def _creator_can_open(db, agent_name: str, creator_id: int) -> bool:
    """Can the creator still open the agent? False for a missing or suspended
    account, and when the read fails: a notice reaches only a person the
    platform can place on the agent."""
    try:
        user = db.get_user_by_id(int(creator_id))
        if not user or user.get("suspended_at") or not user.get("username"):
            return False
        return db.can_user_access_agent(user["username"], agent_name) is True
    except Exception:  # noqa: BLE001 - fail closed: tell nobody
        logger.warning("[ent#1623] could not tell whether the creator can open %s", agent_name,
                       exc_info=True)
        return False


def _address(db, creator_id: int) -> Optional[str]:
    """The creator's account address now, or None (no account, suspended, no address)."""
    user = db.get_user_by_id(int(creator_id))
    if not user or user.get("suspended_at"):
        return None
    address = (user.get("email") or "").strip()
    return address if "@" in address else None


def _notify(*, agent_name: str, schedule_id: str, schedule_name: Optional[str], creator_id: int,
            action: str, actor_is_person: bool, actor_username: Optional[str],
            actor_is_admin: bool) -> Optional[Tuple[str, str, str]]:
    """Synchronous (db, limiter): the notification, then the mail to send as
    (address, subject, body), or None when no mail goes."""
    from database import db
    from db_models import NotificationCreate
    from services import rate_limiter
    from services.email_service import email_service
    from services.turn_tier_service import bounded_label

    if not _creator_can_open(db, agent_name, creator_id):
        logger.info("[ent#1623] schedule %s %s: its creator can no longer open %s, so they are "
                    "not told", schedule_id, action, agent_name)
        return None
    allowed = rate_limiter.check(f"schedule_stop_notice:{schedule_id}", NOTICE_LIMIT,
                                 NOTICE_WINDOW_SECONDS).allowed
    if not allowed:
        logger.info("[ent#1627] schedule %s %s: creator not told again within the hour",
                    schedule_id, action)
        return None
    text = _TEXT[action]
    actor = actor_words(db, agent_name, is_person=actor_is_person, username=actor_username,
                        is_admin=actor_is_admin)
    name = bounded_label(schedule_name, NAME_MAX) or schedule_id
    try:
        db.create_notification(agent_name, NotificationCreate(
            notification_type="info",
            title=text["title"].format(name=name),
            message=text["notice"].format(actor=actor),
            priority="normal",
            category="schedule",
            metadata={"schedule_id": schedule_id, "action": action},
        ))
    except Exception:  # noqa: BLE001 - the action stands; the mail may still go
        logger.warning("[ent#1627] schedule %s %s: notification not written", schedule_id, action,
                       exc_info=True)
    address = _address(db, creator_id)
    if not address or not email_service.own_provider_can_deliver():
        return None
    return address, text["subject"], text["mail"].format(actor=actor, name=name, agent=agent_name)


async def tell_creator(*, agent_name: str, schedule_id: str, schedule_name: Optional[str],
                       creator_id: int, action: str, actor_is_person: bool,
                       actor_username: Optional[str], actor_is_admin: bool) -> None:
    """Tell the creator that `action` happened to their schedule. Never raises."""
    from services.email_service import email_service

    try:
        mail = await asyncio.to_thread(
            _notify, agent_name=agent_name, schedule_id=schedule_id, schedule_name=schedule_name,
            creator_id=creator_id, action=action, actor_is_person=actor_is_person,
            actor_username=actor_username, actor_is_admin=actor_is_admin)
    except Exception:  # noqa: BLE001
        logger.warning("[ent#1627] schedule %s %s: creator not told", schedule_id, action,
                       exc_info=True)
        return
    if mail is None:
        return
    address, subject, body = mail
    try:
        sent = await asyncio.wait_for(email_service.send_html(address, subject, intro=body),
                                      timeout=SEND_TIMEOUT_SECONDS)
    except Exception as e:  # noqa: BLE001 - a timeout included
        logger.warning("[ent#1627] schedule %s %s: mail not sent (%s)", schedule_id, action,
                       type(e).__name__)
        return
    if not sent:
        logger.warning("[ent#1627] schedule %s %s: mail not sent", schedule_id, action)
