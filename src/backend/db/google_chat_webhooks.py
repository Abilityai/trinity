"""Database operations for Google Chat incoming-webhook bindings (GCHAT-WEBHOOK).

One row per (agent, binding name). The webhook URL is the credential (its
`key` and `token` query parameters let anyone post into the space), so it is
stored ONLY inside an AES-256-GCM envelope in `webhook_url_encrypted`
(Invariant #12) and leaves this module only through
`get_decrypted_url`. Every other read returns the row without it.
"""

import json
import logging
import uuid
from typing import List, Optional

from sqlalchemy import and_, delete, insert, select, update

from .engine import get_engine
from .tables import google_chat_webhooks
from utils.helpers import utc_now_iso

logger = logging.getLogger(__name__)

_UNSET = object()

_PUBLIC_COLUMNS = (
    google_chat_webhooks.c.id,
    google_chat_webhooks.c.agent_name,
    google_chat_webhooks.c.name,
    google_chat_webhooks.c.space,
    google_chat_webhooks.c.token_hint,
    google_chat_webhooks.c.message_prefix,
    google_chat_webhooks.c.notify_min_priority,
    google_chat_webhooks.c.enabled,
    google_chat_webhooks.c.last_error,
    google_chat_webhooks.c.last_posted_at,
    google_chat_webhooks.c.created_at,
    google_chat_webhooks.c.updated_at,
    google_chat_webhooks.c.requires_approval,
    google_chat_webhooks.c.approval_notice,
    google_chat_webhooks.c.quiet_hours,
)


def _row(row) -> dict:
    out = dict(row)
    out["enabled"] = bool(out.get("enabled"))
    out["message_prefix"] = out.get("message_prefix") or ""
    out["notify_min_priority"] = out.get("notify_min_priority") or None
    out["requires_approval"] = bool(out.get("requires_approval"))
    out["approval_notice"] = out.get("approval_notice") or None
    out["quiet_hours"] = _quiet(out.get("quiet_hours"))
    return out


def _quiet(raw) -> Optional[dict]:
    """The stored posting window, or None. An unreadable value reads as None
    (posts at any time) and is logged; the service validated it on write."""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("Unreadable quiet_hours on a Google Chat webhook; ignoring it")
        return None
    return value if isinstance(value, dict) and value else None


def _where(agent_name: str, name: str):
    return and_(google_chat_webhooks.c.agent_name == agent_name, google_chat_webhooks.c.name == name)


class GoogleChatWebhookOperations:
    """CRUD for `google_chat_webhooks`."""

    def _encryption(self):
        from services.credential_encryption import CredentialEncryptionService
        return CredentialEncryptionService()

    def _encrypt(self, url: str) -> str:
        return self._encryption().encrypt({"webhook_url": url})

    def _decrypt(self, encrypted: Optional[str]) -> Optional[str]:
        if not encrypted:
            return None
        try:
            return self._encryption().decrypt(encrypted).get("webhook_url")
        except Exception as e:  # never log the value; the class names the failure
            logger.error("Failed to decrypt a Google Chat webhook URL (%s)", type(e).__name__)
            return None

    def create(self, agent_name: str, name: str, *, webhook_url: str, space: str,
               token_hint: Optional[str], message_prefix: str = "",
               notify_min_priority: Optional[str] = None) -> dict:
        """Create the binding, or replace the URL (and settings) of an existing
        one with the same name. Replace keeps the row id and created_at."""
        now = utc_now_iso()
        values = {
            "space": space,
            "webhook_url_encrypted": self._encrypt(webhook_url),
            "token_hint": token_hint,
            "message_prefix": message_prefix or "",
            "notify_min_priority": notify_min_priority or None,
            "last_error": None,
            "updated_at": now,
        }
        with get_engine().begin() as conn:
            existing = conn.execute(
                select(google_chat_webhooks.c.id).where(_where(agent_name, name))
            ).first()
            if existing:
                conn.execute(update(google_chat_webhooks).where(_where(agent_name, name)).values(**values))
            else:
                conn.execute(insert(google_chat_webhooks).values(
                    id=uuid.uuid4().hex, agent_name=agent_name, name=name, enabled=1,
                    created_at=now, **values,
                ))
        return self.get(agent_name, name)

    def get(self, agent_name: str, name: str) -> Optional[dict]:
        with get_engine().connect() as conn:
            row = conn.execute(select(*_PUBLIC_COLUMNS).where(_where(agent_name, name))).mappings().first()
        return _row(row) if row else None

    def get_decrypted_url(self, agent_name: str, name: str) -> Optional[str]:
        with get_engine().connect() as conn:
            enc = conn.execute(
                select(google_chat_webhooks.c.webhook_url_encrypted).where(_where(agent_name, name))
            ).scalar()
        return self._decrypt(enc)

    def list_for_agent(self, agent_name: str) -> List[dict]:
        stmt = (select(*_PUBLIC_COLUMNS)
                .where(google_chat_webhooks.c.agent_name == agent_name)
                .order_by(google_chat_webhooks.c.name))
        with get_engine().connect() as conn:
            return [_row(r) for r in conn.execute(stmt).mappings().all()]

    def count_for_agent(self, agent_name: str) -> int:
        return len(self.list_for_agent(agent_name))

    def update_settings(self, agent_name: str, name: str, *, message_prefix=_UNSET, enabled=_UNSET,
                        notify_min_priority=_UNSET, requires_approval=_UNSET, approval_notice=_UNSET,
                        quiet_hours=_UNSET) -> bool:
        """Change settings only; the URL stays. `""` clears the prefix or the
        notification threshold; `{}` clears quiet hours. False when the binding
        does not exist."""
        values = {"updated_at": utc_now_iso()}
        if message_prefix is not _UNSET and message_prefix is not None:
            values["message_prefix"] = message_prefix
        if enabled is not _UNSET and enabled is not None:
            values["enabled"] = 1 if enabled else 0
        if notify_min_priority is not _UNSET and notify_min_priority is not None:
            values["notify_min_priority"] = notify_min_priority or None
        if requires_approval is not _UNSET and requires_approval is not None:
            values["requires_approval"] = 1 if requires_approval else 0
        if approval_notice is not _UNSET and approval_notice is not None:
            values["approval_notice"] = approval_notice or None
        if quiet_hours is not _UNSET and quiet_hours is not None:
            values["quiet_hours"] = json.dumps(quiet_hours, sort_keys=True) if quiet_hours else None
        with get_engine().begin() as conn:
            result = conn.execute(update(google_chat_webhooks).where(_where(agent_name, name)).values(**values))
        return result.rowcount > 0

    def record_error(self, agent_name: str, name: str, error: str) -> None:
        with get_engine().begin() as conn:
            conn.execute(update(google_chat_webhooks).where(_where(agent_name, name))
                         .values(last_error=(error or "")[:300], updated_at=utc_now_iso()))

    def record_posted(self, agent_name: str, name: str) -> None:
        now = utc_now_iso()
        with get_engine().begin() as conn:
            conn.execute(update(google_chat_webhooks).where(_where(agent_name, name))
                         .values(last_error=None, last_posted_at=now))

    def delete(self, agent_name: str, name: str) -> bool:
        with get_engine().begin() as conn:
            result = conn.execute(delete(google_chat_webhooks).where(_where(agent_name, name)))
        return result.rowcount > 0
