"""Signing in from a Slack direct message with an emailed code
(abilityai/trinity-enterprise#1688).

`login you@example.com`, then the 6-digit code. A redeemed code is stored per
Slack user and workspace (`slack_sign_ins`), and only it may name an account:
an address from the Slack profile lets a person in and identifies nobody.
Whether the address matches an account on the agent that was written to, and
for how long, is `turn_tier_service.door_match`'s decision, as on Telegram and
WhatsApp.

The router calls this through `SlackAdapter.handle_sign_in`, before the agent's
container is looked at. A message answered here never becomes a turn and is
stored nowhere.
"""
import asyncio
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from database import db
from services import channel_login_limit, login_policy_gate
from services.email_service import email_service
from services.turn_tier_service import CHAT_LINK_MATCH_MAX_AGE_DAYS, door_match
from utils.helpers import parse_iso_timestamp

logger = logging.getLogger(__name__)

_CODE_MINUTES = 10
# Longer than Slack keeps retrying one event.
_CLAIM_SECONDS = 2 * 60 * 60
_BARE_CODE_MAX_CHARS = 40

USAGE = "Send `login your@email.com` and I'll email you a 6-digit code. Then reply with the code."
BAD_ADDRESS = "That doesn't look like an email address. Try `login you@example.com`."
NOT_WAITING = "I'm not waiting for a code from you. Send `login your@email.com` first."
INVALID = "Invalid or expired code. Try again or request a new one."
LOCKED = "Too many attempts. Try again in a few minutes."
SUSPENDED = "This account is suspended. Contact the agent's owner."
UNAVAILABLE = "Sign-in is unavailable right now. Try again in a few minutes."
UNREADABLE = "I couldn't check your sign-in just now. Please try again in a moment."
IN_CHANNEL = "Sign in from a direct message to me, not here."
NOT_SIGNED_IN = "You're not signed in. Send `login your@email.com` to sign in."
SIGNED_OUT = "You're signed out. Send `login your@email.com` to sign in again."

# Strong refs, so a detached code send is not garbage-collected mid-flight.
_code_tasks: set = set()
# Checking, redeeming and counting a guess is one step, so guesses sent at once
# do not all pass the budget.
_guess_lock = threading.Lock()


# -- the words ----------------------------------------------------------------

_LINK = re.compile(r"<mailto:[^|>]*\|([^>]*)>|<mailto:([^>]*)>")
_MENTIONS = re.compile(r"^(?:<@[A-Z0-9]+(?:\|[^>]*)?>\s*)+")
# Six digits, or two groups of three, that are not part of a longer number.
_CODE = r"\d{3}[ -]?\d{3}"
_CODE_ANYWHERE = re.compile(rf"(?<!\d)(?<!\d[ -]){_CODE}(?![ -]?\d)")
_ADDRESS = re.compile(r"[^\s@<>|]+@[^\s@<>|]+\.[^\s@<>|]+")


@dataclass(frozen=True)
class Command:
    """`kind`: help, address, bad_address, code, bare_code, logout or whoami.
    `bare_code` is six digits without the word `login`: a code only while one
    is awaited, an ordinary message otherwise."""
    kind: str
    value: str = ""


def parse(text: Optional[str]) -> Optional[Command]:
    """The sign-in command a WHOLE message is, or None for the agent's."""
    words = _LINK.sub(lambda m: m.group(1) or m.group(2) or "", text or "").strip()
    words = _MENTIONS.sub("", words).strip().strip("`").strip().removeprefix("/")
    lowered = words.lower().rstrip(".,;!")
    if lowered == "login":
        return Command("help")
    if lowered in ("logout", "whoami"):
        return Command(lowered)
    if lowered.startswith("login "):
        value = lowered[len("login "):].strip()
        if re.fullmatch(_CODE, value):
            return Command("code", re.sub(r"\D", "", value))
        if "@" in value and not re.search(r"[\s<>]", value):
            ok = len(value) <= 254 and _ADDRESS.fullmatch(value)
            return Command("address", value) if ok else Command("bad_address")
    if len(words) <= _BARE_CODE_MAX_CHARS:
        code = _CODE_ANYWHERE.search(words)
        if code:
            return Command("bare_code", re.sub(r"\D", "", code.group(0)))
    return None


# -- what Redis holds: the awaited address, and which message was answered ----

class _Unavailable(Exception):
    """Redis cannot say. No code is made, and a typed one is not passed on."""


def _redis():
    from routers.auth import get_redis_client
    client = get_redis_client()
    if client is None:
        raise _Unavailable
    return client


def _pending_key(team_id: str, user_id: str) -> str:
    return f"slack_sign_in_pending:{team_id}:{user_id}"


def _awaited_address(team_id: str, user_id: str) -> Optional[str]:
    try:
        value = _redis().get(_pending_key(team_id, user_id))
    except _Unavailable:
        raise
    except Exception as e:
        raise _Unavailable from e
    return value.decode() if isinstance(value, bytes) else value


def _await_code(team_id: str, user_id: str, email: str) -> None:
    try:
        _redis().set(_pending_key(team_id, user_id), email, ex=_CODE_MINUTES * 60)
    except _Unavailable:
        raise
    except Exception as e:
        raise _Unavailable from e


def forget_awaited_code(team_id: str, user_id: str) -> None:
    """Best-effort: a code that stays awaited expires by itself."""
    try:
        _redis().delete(_pending_key(team_id, user_id))
    except Exception as e:  # noqa: BLE001
        logger.warning("Could not clear a Slack sign-in: %s", type(e).__name__)


def _seen_key(team_id: str, channel_id: str, ts: str) -> str:
    return f"slack_sign_in_seen:{team_id}:{channel_id}:{ts}"


def _first_delivery(team_id: str, channel_id: str, ts: str) -> bool:
    """Claim a sign-in message. Slack may deliver one message twice, or once to
    each of two bots; a second reading would call a good code used, or charge a
    wrong one again."""
    if not ts:
        return True
    try:
        return bool(_redis().set(_seen_key(team_id, channel_id, ts), "1", nx=True, ex=_CLAIM_SECONDS))
    except _Unavailable:
        raise
    except Exception as e:
        raise _Unavailable from e


def _already_answered(team_id: str, channel_id: str, ts: str) -> bool:
    try:
        return bool(ts) and bool(_redis().exists(_seen_key(team_id, channel_id, ts)))
    except _Unavailable:
        raise
    except Exception as e:
        raise _Unavailable from e


# -- the attempt budget, shared with the older code step ----------------------

def attempts_left(email: str) -> bool:
    """The address's sign-in budget, the one the web sign-in and the other
    doors charge (abilityai/trinity-enterprise#1625)."""
    from fastapi import HTTPException
    from routers.auth import check_login_rate_limit_account_only
    try:
        check_login_rate_limit_account_only(email)
    except HTTPException:
        return False
    return True


def attempts_are_counted() -> bool:
    """False while Redis is down: the budget then lets every guess through, so
    a redeemed code must not name an account."""
    try:
        return bool(_redis().ping())
    except Exception:  # noqa: BLE001 - not counted
        return False


def record_attempt(email: str, success: bool) -> None:
    from routers.auth import record_login_attempt_account_only
    record_login_attempt_account_only(email, success=success)


# -- which address a direct message uses --------------------------------------

def choose_address(
    agent_name: str, row: dict, profile: Optional[str]
) -> Tuple[Optional[str], Optional[str]]:
    """(address, link time) of a signed-in person's direct message. The time is
    set only when the address names an account on this agent. Signing in never
    takes away access the profile address gives, and never hides that it
    belongs to a suspended account."""
    signed = row["verified_email"]
    for address in (profile, signed):
        if address and db.is_email_account_suspended(address):
            return address, None        # the access gate refuses it
    signed_in = db.email_has_agent_access(agent_name, signed)
    profile_in = bool(profile) and db.email_has_agent_access(agent_name, profile)
    # A match may rest on a seat, which the access gate does not ask about.
    loses_access = profile_in and not signed_in and not db.get_access_policy(agent_name).get("open_access")
    if not loses_access and door_match(
            db, agent_name, signed, link_verified_at=row["verified_at"]) is not None:
        return signed, row["verified_at"]
    if profile_in:
        return profile, None
    if signed_in:
        return signed, None
    return profile or signed, None


# -- the commands -------------------------------------------------------------

def _code_purpose(team_id: str, user_id: str) -> str:
    """A code made for one Slack user opens neither a web sign-in nor anybody
    else's Slack."""
    return f"slack_sign_in:{team_id}:{user_id}"


async def _send_code_if_allowed(team_id: str, user_id: str, email: str) -> None:
    """Mint and send off the reply path, while the login policy refuses codes."""
    try:
        if not login_policy_gate.email_code_allowed_for(email):
            return
        made = await asyncio.to_thread(
            db.create_login_code, email, expiry_minutes=_CODE_MINUTES, purpose=_code_purpose(team_id, user_id))
        await email_service.send_verification_code(email, made["code"])
    except Exception:
        logger.exception("Failed to issue a Slack sign-in code")


async def _request_code(team_id: str, user_id: str, email: str) -> str:
    if not await asyncio.to_thread(
            channel_login_limit.login_code_request_allowed, "slack", team_id, f"{team_id}:{user_id}", email):
        return channel_login_limit.OVER_LIMIT_REPLY
    # Awaited before it is sent: a code nobody awaits would go to the agent.
    await asyncio.to_thread(_await_code, team_id, user_id, email)
    await asyncio.to_thread(db.delete_slack_pending_verification, user_id, team_id)     # one flow at a time
    sent = f"I sent a 6-digit code to {email}. Reply with the code here. It expires in {_CODE_MINUTES} minutes."
    # ent#849: while the policy refuses codes every address takes this path, so
    # neither the reply nor its timing tells a member from an outsider.
    if not login_policy_gate.email_code_allowed():
        task = asyncio.create_task(_send_code_if_allowed(team_id, user_id, email))
        _code_tasks.add(task)
        task.add_done_callback(_code_tasks.discard)
        return sent
    made = await asyncio.to_thread(
        db.create_login_code, email, expiry_minutes=_CODE_MINUTES, purpose=_code_purpose(team_id, user_id))
    try:
        delivered = await email_service.send_verification_code(email, made["code"])
    except Exception as e:  # noqa: BLE001
        logger.warning("Slack sign-in email failed: %s", type(e).__name__)
        delivered = False
    if not delivered:
        await asyncio.to_thread(forget_awaited_code, team_id, user_id)
        return f"I couldn't send the email to {email}. Ask the agent's owner to check email delivery."
    return sent


def _redeem(team_id: str, user_id: str, email: str, code: str) -> Optional[str]:
    """Why the code is refused, or None: redeemed and the sign-in is stored."""
    with _guess_lock:
        if not attempts_left(email):
            return LOCKED
        # ent#849: refused before redeeming, worded like a wrong code.
        if not login_policy_gate.email_code_allowed_for(email) or not db.verify_login_code(
                email, code, purpose=_code_purpose(team_id, user_id)):
            record_attempt(email, success=False)
            return INVALID
        record_attempt(email, success=True)
    forget_awaited_code(team_id, user_id)
    if db.is_email_account_suspended(email):
        return SUSPENDED
    db.set_slack_sign_in(team_id, user_id, email)
    logger.info("[SLACK] Sign-in stored: team=%s user=%s", team_id, user_id)
    return None


def _welcome(adapter, message, agent_name: str, email: str, profile: Optional[str]) -> str:
    """What a new sign-in means on this agent."""
    row = db.get_slack_sign_in(message.metadata["team_id"], message.sender_id)
    address, matched_at = choose_address(agent_name, row, profile)
    if matched_at:
        return (f"You're signed in as {email}. For {CHAT_LINK_MATCH_MAX_AGE_DAYS} days your direct messages "
                "here count as coming from that account. Send `logout` to go back.")
    if db.is_email_account_suspended(address):
        return SUSPENDED
    if db.email_has_agent_access(agent_name, address) or db.get_access_policy(agent_name).get("open_access"):
        return f"You're signed in as {email}. You can chat normally now. Send `logout` to sign out."
    try:
        db.upsert_access_request(agent_name, email, "slack", identity=adapter.requester_identity(message))
    except Exception as e:  # noqa: BLE001
        logger.error("Failed to file a Slack access request on agent=%s: %s", agent_name, e)
    return (f"You're signed in as {email}. Your access request is pending approval. "
            "I'll let you know once the agent owner responds.")


def _who(agent_name: str, row: Optional[dict]) -> str:
    if not row:
        return NOT_SIGNED_IN
    email, verified_at = row["verified_email"], row["verified_at"]
    if db.is_email_account_suspended(email):
        return SUSPENDED
    if door_match(db, agent_name, email, link_verified_at=verified_at) is not None:
        return f"You're signed in as {email}. Send `logout` to sign out."
    if _is_old(verified_at):
        return (f"Your sign-in as {email} is older than {CHAT_LINK_MATCH_MAX_AGE_DAYS} days, so your messages no "
                f"longer count as coming from that account. Send `login {email}` to renew it.")
    if door_match(db, agent_name, email) is not None:
        return (f"You signed in as {email} before that account was made, so your messages don't count as coming "
                f"from it. Send `login {email}` to renew it.")
    return (f"You're signed in as {email}, but I can't match that address to an account with access to this "
            "agent, so I treat you as a visitor here.")


def _is_old(verified_at: str) -> bool:
    try:
        moment = parse_iso_timestamp(verified_at)
    except (ValueError, TypeError):
        return True
    return datetime.now(timezone.utc) - moment >= timedelta(days=CHAT_LINK_MATCH_MAX_AGE_DAYS)


async def answer(adapter, message, agent_name: str) -> Tuple[bool, Optional[str]]:
    """(handled, reply) for one Slack message. Handled with no reply: a second
    delivery of a message already answered."""
    command = parse(message.text)
    if command is None:
        return False, None
    team_id, user_id = message.metadata.get("team_id"), message.sender_id
    if not team_id or not user_id:
        return False, None
    dm = message.metadata.get("is_dm") is True
    if not dm and command.kind not in ("address", "code", "bare_code"):
        return False, None              # the bare words mean nothing in a channel

    try:
        awaited = await asyncio.to_thread(_awaited_address, team_id, user_id)
        if command.kind == "bare_code" and not awaited:
            # An ordinary message is never claimed: another bot may read it too.
            return await asyncio.to_thread(
                _already_answered, team_id, message.channel_id, message.timestamp), None
        if not await asyncio.to_thread(_first_delivery, team_id, message.channel_id, message.timestamp):
            return True, None
        if not dm:
            if command.kind != "address":
                await asyncio.to_thread(forget_awaited_code, team_id, user_id)      # others can read it
            return True, IN_CHANNEL
        if command.kind == "address":
            return True, await _request_code(team_id, user_id, command.value)
        if command.kind in ("code", "bare_code"):
            if not awaited:
                return True, NOT_WAITING
            refused = await asyncio.to_thread(_redeem, team_id, user_id, awaited, command.value)
            if refused:
                return True, refused
            profile = await adapter.profile_address(message)
            return True, await asyncio.to_thread(_welcome, adapter, message, agent_name, awaited, profile)
    except _Unavailable:
        if command.kind in ("address", "code", "bare_code"):
            return True, UNAVAILABLE if dm else IN_CHANNEL

    if command.kind == "help":
        return True, USAGE
    if command.kind == "bad_address":
        return True, BAD_ADDRESS
    if command.kind == "logout":
        await asyncio.to_thread(forget_awaited_code, team_id, user_id)
        signed_out = await asyncio.to_thread(db.delete_slack_sign_in, team_id, user_id)
        return True, SIGNED_OUT if signed_out else NOT_SIGNED_IN
    row = await asyncio.to_thread(db.get_slack_sign_in, team_id, user_id)
    return True, await asyncio.to_thread(_who, agent_name, row)
