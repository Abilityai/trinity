"""Database operations for Google Chat posts held for approval (GCHAT-APPROVAL).

A post to a binding with `requires_approval` is stored here with the exact text
and card that will be sent, and an operator-queue approval ask. `status` only
moves forward, and every move is a compare-and-set, so a held post is sent at
most once whatever calls in (the ending observer, the reconcile sweep, a
retry): pending -> sending -> sent | failed, or pending -> rejected | expired.
"""

import uuid
from typing import List, Optional

from sqlalchemy import and_, insert, select, update

from .engine import get_engine
from .tables import google_chat_webhook_held_posts as held
from utils.helpers import utc_now_iso

OPEN = ("pending",)


class GoogleChatWebhookHeldPostOperations:
    """CRUD and compare-and-set transitions for `google_chat_webhook_held_posts`."""

    def create(self, agent_name: str, webhook_name: str, *, request_id: str, text: str,
               card_json: Optional[str], thread_key: Optional[str]) -> dict:
        now = utc_now_iso()
        row_id = uuid.uuid4().hex
        with get_engine().begin() as conn:
            conn.execute(insert(held).values(
                id=row_id, agent_name=agent_name, webhook_name=webhook_name, request_id=request_id,
                text=text, card_json=card_json, thread_key=thread_key, status="pending",
                created_at=now, updated_at=now))
        return self.get(row_id)

    def get(self, row_id: str) -> Optional[dict]:
        with get_engine().connect() as conn:
            row = conn.execute(select(held).where(held.c.id == row_id)).mappings().first()
        return dict(row) if row else None

    def get_by_request_id(self, request_id: str) -> Optional[dict]:
        with get_engine().connect() as conn:
            row = conn.execute(select(held).where(held.c.request_id == request_id)).mappings().first()
        return dict(row) if row else None

    def set_ask(self, row_id: str, ask_id: str) -> None:
        with get_engine().begin() as conn:
            conn.execute(update(held).where(held.c.id == row_id).values(ask_id=ask_id, updated_at=utc_now_iso()))

    def transition(self, row_id: str, from_status: str, to_status: str, *, detail: Optional[str] = None,
                   decided_by: Optional[str] = None, message_name: Optional[str] = None) -> bool:
        """Move one row from `from_status` to `to_status`; False when another
        writer moved it first (nothing is written then)."""
        values = {"status": to_status, "updated_at": utc_now_iso()}
        if detail is not None:
            values["detail"] = detail[:300]
        if decided_by is not None:
            values["decided_by"] = decided_by[:200]
        if message_name is not None:
            values["message_name"] = message_name[:300]
        with get_engine().begin() as conn:
            result = conn.execute(update(held).where(and_(held.c.id == row_id, held.c.status == from_status))
                                  .values(**values))
        return result.rowcount == 1

    def list_open(self, agent_name: Optional[str] = None) -> List[dict]:
        stmt = select(held).where(held.c.status.in_(OPEN))
        if agent_name:
            stmt = stmt.where(held.c.agent_name == agent_name)
        with get_engine().connect() as conn:
            return [dict(r) for r in conn.execute(stmt.order_by(held.c.created_at)).mappings().all()]

    def list_for_binding(self, agent_name: str, webhook_name: str, limit: int = 50) -> List[dict]:
        stmt = (select(held).where(and_(held.c.agent_name == agent_name, held.c.webhook_name == webhook_name))
                .order_by(held.c.created_at.desc()).limit(limit))
        with get_engine().connect() as conn:
            return [dict(r) for r in conn.execute(stmt).mappings().all()]
