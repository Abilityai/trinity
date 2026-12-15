"""
Database operations for Google Chat bindings (GCHAT-001).

One binding per agent. The service-account key JSON, project id and Pub/Sub
subscription are stored together in one AES-256-GCM JSON envelope
(`credentials_encrypted`, Invariant #12) and are only ever decrypted by
`get_credentials` / `find_agent_by_subscription`. Every other read returns the
non-secret columns, so a binding dict can be logged or returned without
carrying the key.

SQLAlchemy Core over `db/tables.py`, so it runs on SQLite and PostgreSQL.
"""

import json
import logging
from typing import List, Optional

from sqlalchemy import delete, select, update

from .engine import get_engine, make_insert
from .tables import google_chat_bindings
from utils.helpers import utc_now_iso

logger = logging.getLogger(__name__)

_CREDENTIAL_FIELDS = ("service_account_key", "project_id", "subscription")
_SETTING_FIELDS = ("allowed_spaces", "allowed_emails", "allow_direct_messages", "allow_proactive", "enabled")
_LAST_ERROR_MAX = 500


def _dump_list(values) -> str:
    return json.dumps([str(v) for v in (values or [])])


def _load_list(raw) -> List[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [str(v) for v in data] if isinstance(data, list) else []


def _flag(value, default: bool) -> bool:
    return default if value is None else bool(value)


class GoogleChatChannelOperations:
    """Operations for the google_chat_bindings table."""

    def _svc(self):
        from services.credential_encryption import CredentialEncryptionService
        return CredentialEncryptionService()

    def _encrypt(self, credentials: dict) -> str:
        return self._svc().encrypt({k: credentials.get(k) for k in _CREDENTIAL_FIELDS})

    def _decrypt(self, encrypted: str) -> Optional[dict]:
        try:
            data = self._svc().decrypt(encrypted)
        except Exception as e:  # noqa: BLE001 - never echo the envelope
            logger.error("Failed to decrypt Google Chat credentials: %s", type(e).__name__)
            return None
        return {k: data.get(k) for k in _CREDENTIAL_FIELDS}

    @staticmethod
    def _row_to_binding(row) -> dict:
        return {
            "agent_name": row["agent_name"],
            "allowed_spaces": _load_list(row["allowed_spaces"]),
            "allowed_emails": _load_list(row["allowed_emails"]),
            "allow_direct_messages": _flag(row["allow_direct_messages"], True),
            "allow_proactive": _flag(row["allow_proactive"], False),
            "enabled": _flag(row["enabled"], True),
            "last_error": row["last_error"],
            "last_event_at": row["last_event_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    _PUBLIC_COLUMNS = (
        google_chat_bindings.c.agent_name,
        google_chat_bindings.c.allowed_spaces,
        google_chat_bindings.c.allowed_emails,
        google_chat_bindings.c.allow_direct_messages,
        google_chat_bindings.c.allow_proactive,
        google_chat_bindings.c.enabled,
        google_chat_bindings.c.last_error,
        google_chat_bindings.c.last_event_at,
        google_chat_bindings.c.created_at,
        google_chat_bindings.c.updated_at,
    )

    def upsert_binding(
        self,
        agent_name: str,
        credentials: dict,
        allowed_spaces: Optional[List[str]] = None,
        allowed_emails: Optional[List[str]] = None,
        allow_direct_messages: bool = True,
        allow_proactive: bool = False,
    ) -> dict:
        """Create or replace an agent's binding (credentials re-encrypted)."""
        now = utc_now_iso()
        encrypted = self._encrypt(credentials)
        values = {
            "credentials_encrypted": encrypted,
            "allowed_spaces": _dump_list(allowed_spaces),
            "allowed_emails": _dump_list([e.strip().lower() for e in (allowed_emails or []) if e.strip()]),
            "allow_direct_messages": 1 if allow_direct_messages else 0,
            "allow_proactive": 1 if allow_proactive else 0,
            "enabled": 1,
            "last_error": None,
            "updated_at": now,
        }
        stmt = make_insert(google_chat_bindings).values(
            agent_name=agent_name, created_at=now, **values
        ).on_conflict_do_update(index_elements=[google_chat_bindings.c.agent_name], set_=values)
        with get_engine().begin() as conn:
            conn.execute(stmt)
        return self.get_binding(agent_name)

    def get_binding(self, agent_name: str) -> Optional[dict]:
        stmt = select(*self._PUBLIC_COLUMNS).where(google_chat_bindings.c.agent_name == agent_name)
        with get_engine().connect() as conn:
            row = conn.execute(stmt).mappings().first()
        return self._row_to_binding(row) if row else None

    def list_bindings(self, enabled_only: bool = False) -> List[dict]:
        stmt = select(*self._PUBLIC_COLUMNS).order_by(google_chat_bindings.c.agent_name)
        with get_engine().connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        out = [self._row_to_binding(r) for r in rows]
        return [b for b in out if b["enabled"]] if enabled_only else out

    def get_credentials(self, agent_name: str) -> Optional[dict]:
        stmt = select(google_chat_bindings.c.credentials_encrypted).where(
            google_chat_bindings.c.agent_name == agent_name)
        with get_engine().connect() as conn:
            row = conn.execute(stmt).first()
        return self._decrypt(row[0]) if row else None

    def find_agent_by_subscription(self, subscription: str) -> Optional[str]:
        """The agent bound to this subscription, if any (decrypts each row)."""
        stmt = select(google_chat_bindings.c.agent_name, google_chat_bindings.c.credentials_encrypted)
        with get_engine().connect() as conn:
            rows = conn.execute(stmt).all()
        for agent_name, encrypted in rows:
            creds = self._decrypt(encrypted)
            if creds and creds.get("subscription") == subscription:
                return agent_name
        return None

    def update_settings(self, agent_name: str, **fields) -> bool:
        values = {}
        for key in _SETTING_FIELDS:
            if key not in fields or fields[key] is None:
                continue
            v = fields[key]
            if key == "allowed_spaces":
                values[key] = _dump_list(v)
            elif key == "allowed_emails":
                values[key] = _dump_list([e.strip().lower() for e in v if e and e.strip()])
            else:
                values[key] = 1 if v else 0
        if not values:
            return self.get_binding(agent_name) is not None
        values["updated_at"] = utc_now_iso()
        stmt = update(google_chat_bindings).where(
            google_chat_bindings.c.agent_name == agent_name).values(**values)
        with get_engine().begin() as conn:
            return conn.execute(stmt).rowcount > 0

    def record_event(self, agent_name: str) -> None:
        stmt = update(google_chat_bindings).where(
            google_chat_bindings.c.agent_name == agent_name
        ).values(last_event_at=utc_now_iso(), last_error=None)
        with get_engine().begin() as conn:
            conn.execute(stmt)

    def record_error(self, agent_name: str, error: Optional[str]) -> None:
        value = (error or None) and str(error)[:_LAST_ERROR_MAX]
        stmt = update(google_chat_bindings).where(
            google_chat_bindings.c.agent_name == agent_name).values(last_error=value)
        with get_engine().begin() as conn:
            conn.execute(stmt)

    def delete_binding(self, agent_name: str) -> bool:
        stmt = delete(google_chat_bindings).where(google_chat_bindings.c.agent_name == agent_name)
        with get_engine().begin() as conn:
            return conn.execute(stmt).rowcount > 0
