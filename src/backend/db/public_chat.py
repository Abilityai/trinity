"""
Database operations for public chat session persistence (Phase 12.2.5: PUB-005).

Handles:
- Public chat session management (email and anonymous)
- Message persistence
- Context building for multi-turn conversations

Converted from raw sqlite3 to SQLAlchemy Core (#300) so it runs unchanged on
both SQLite and PostgreSQL. Queries are built from the
``public_chat_sessions`` / ``public_chat_messages`` tables in ``db/tables.py``
(dialect-agnostic expressions, no ``?`` placeholders), and the engine is
resolved from ``DATABASE_URL`` via ``db/engine.py``. The public API of
``PublicChatOperations`` is unchanged.
"""

import logging
import secrets
from datetime import datetime
from typing import Optional, List

from sqlalchemy import select, insert, update, delete, and_, or_
from sqlalchemy.exc import IntegrityError

from .engine import get_engine
from .tables import public_chat_sessions, public_chat_messages
from db_models import PublicChatSession, PublicChatMessage
from utils.helpers import utc_now_iso

logger = logging.getLogger(__name__)

# Header injected into every public chat request so agents know they're serving a public user
PUBLIC_LINK_MODE_HEADER = "### Trinity: Public Link Access Mode"

# trinity#3402: the `gate_hold` of a row written naming a gated skill, before the
# gate decided — the one value a verdict may overwrite (`mark_messages_held`).
GATE_HOLD_NAMED = "named"

# The `identifier_type` of a session set aside when the `email` session for the
# same key was created (`get_or_create_session(reclaim_identifier=True)`). It is
# re-keyed `retired:<its row id>` and keeps its messages. No lookup asks for
# this kind, and the key is neither an address nor an anonymous session id (the
# colon), so no create can collide with it.
RETIRED_KIND = "retired"

# Insert attempts in `get_or_create_session`: the first, one after a holder is
# retired, and one more for a holder that went away in between.
_CREATE_ATTEMPTS = 3


class SessionIdentifierInUseError(Exception):
    """The identifier is held, under this link, by a session of another kind.

    The message names no identifier: an `email` session's identifier is an address.
    """


class PublicChatOperations:
    """Operations for managing public chat sessions and messages."""

    @staticmethod
    def _row_to_session(row) -> PublicChatSession:
        """Convert a database row to a PublicChatSession model."""
        return PublicChatSession(
            id=row["id"],
            link_id=row["link_id"],
            session_identifier=row["session_identifier"],
            identifier_type=row["identifier_type"],
            created_at=datetime.fromisoformat(row["created_at"]),
            last_message_at=datetime.fromisoformat(row["last_message_at"]),
            message_count=row["message_count"],
            total_cost=row["total_cost"]
        )

    @staticmethod
    def _row_to_message(row) -> PublicChatMessage:
        """Convert a database row to a PublicChatMessage model."""
        return PublicChatMessage(
            id=row["id"],
            session_id=row["session_id"],
            role=row["role"],
            content=row["content"],
            timestamp=datetime.fromisoformat(row["timestamp"]),
            cost=row["cost"],
            # #903: nullable on pre-migration rows — `row.get` keeps the mapper
            # backward-compatible if a row is projected without the columns.
            sender_email=row.get("sender_email"),
            sender_label=row.get("sender_label"),
            gate_hold=row.get("gate_hold"),
        )

    @staticmethod
    def _normalize_identifier(session_identifier: str, identifier_type: str) -> str:
        """An `email` identifier is stored stripped and lowercased; any other
        kind is stored verbatim (#3443: an anonymous token keeps its case)."""
        if identifier_type == 'email':
            return session_identifier.strip().lower()
        return session_identifier

    def get_or_create_session(
        self,
        link_id: str,
        session_identifier: str,
        identifier_type: str,
        *,
        reclaim_identifier: bool = False,
    ) -> PublicChatSession:
        """
        Get the session of this kind for the link and identifier, or create it.

        A session is addressed by its identifier AND its kind: a row of another
        kind under the same identifier is never returned. The table is unique on
        ``(link_id, session_identifier)``, so such a row makes the insert fail,
        and then:

        - by default the create is refused with ``SessionIdentifierInUseError``;
        - with ``reclaim_identifier`` (the verified-email path), an ``anonymous``
          holder is retired — kind ``RETIRED_KIND``, re-keyed
          ``retired:<its row id>``, messages kept — and the session is created. A holder of any other kind
          still refuses.

        Fails closed: when the key is held by a kind that was not asked for, the
        caller gets an error, never that row.

        Args:
            link_id: The public link ID (the agent name for a channel session)
            session_identifier: Email or anonymous token (or a channel key)
            identifier_type: 'email' or 'anonymous' (or a channel name)
            reclaim_identifier: retire an ``anonymous`` holder of the key

        Returns:
            PublicChatSession model
        """
        normalized_identifier = self._normalize_identifier(session_identifier, identifier_type)
        key = and_(
            public_chat_sessions.c.link_id == link_id,
            public_chat_sessions.c.session_identifier == normalized_identifier,
        )

        with get_engine().begin() as conn:
            # Try to find existing session
            row = conn.execute(
                select(public_chat_sessions).where(
                    and_(key, public_chat_sessions.c.identifier_type == identifier_type)
                )
            ).mappings().first()
            if row:
                return self._row_to_session(row)

            # Create new session
            session_id = secrets.token_urlsafe(16)
            now = utc_now_iso()

            # F-RACE (#903): thread-scoping drops sender_id from the channel key,
            # so two *different* users can now race select-then-insert on a
            # brand-new thread. The UNIQUE(link_id, session_identifier) constraint
            # makes the loser's INSERT raise; catch it, look up who holds the key
            # and return that row when it is of this kind (the
            # idempotency_service.claim() pattern).
            # Dialect-safe: SQLite + PostgreSQL both surface IntegrityError.
            for _ in range(_CREATE_ATTEMPTS):
                try:
                    with conn.begin_nested():
                        conn.execute(
                            insert(public_chat_sessions).values(
                                id=session_id,
                                link_id=link_id,
                                session_identifier=normalized_identifier,
                                identifier_type=identifier_type,
                                created_at=now,
                                last_message_at=now,
                                message_count=0,
                                total_cost=0.0,
                            )
                        )
                    break
                except IntegrityError as exc:
                    failed_insert = exc

                # One lookup, then branch on the holder's kind: two reads would
                # leave a window in which a concurrent creator's row of THIS
                # kind is taken for a holder of another.
                holder = conn.execute(select(public_chat_sessions).where(key)).mappings().first()
                if holder is None:
                    continue  # the holder went away, or this was no key collision
                if holder["identifier_type"] == identifier_type:
                    return self._row_to_session(holder)
                if not (reclaim_identifier and holder["identifier_type"] == 'anonymous'):
                    raise SessionIdentifierInUseError(
                        "the identifier is held by a session of another kind"
                    )
                # Kind and identifier are in the predicate, so a second creator
                # retiring the same holder matches no row.
                conn.execute(
                    update(public_chat_sessions)
                    .where(
                        and_(
                            public_chat_sessions.c.id == holder["id"],
                            public_chat_sessions.c.session_identifier == normalized_identifier,
                            public_chat_sessions.c.identifier_type == 'anonymous',
                        )
                    )
                    .values(
                        session_identifier=f"{RETIRED_KIND}:{holder['id']}",
                        identifier_type=RETIRED_KIND,
                    )
                )
                logger.info(
                    "public chat session %s retired: a session of kind %s was created under its identifier",
                    holder["id"], identifier_type,
                )
            else:
                raise failed_insert

            # Return the new session
            row = conn.execute(
                select(public_chat_sessions).where(public_chat_sessions.c.id == session_id)
            ).mappings().first()
            return self._row_to_session(row)

    def get_session_by_identifier(
        self,
        link_id: str,
        session_identifier: str,
        identifier_type: str,
    ) -> Optional[PublicChatSession]:
        """Look up the session of one kind for a link and identifier.

        The kind is part of the address. An ``email`` session is reached only as
        ``email``, by the address in any case; a session of any other kind only
        by the exact identifier it was stored under (#3443: a mixed-case
        anonymous token finds the row it created, and no other).
        """
        with get_engine().connect() as conn:
            row = conn.execute(
                select(public_chat_sessions).where(
                    and_(
                        public_chat_sessions.c.link_id == link_id,
                        public_chat_sessions.c.session_identifier
                        == self._normalize_identifier(session_identifier, identifier_type),
                        public_chat_sessions.c.identifier_type == identifier_type,
                    )
                )
            ).mappings().first()
            return self._row_to_session(row) if row else None

    def get_session(self, session_id: str) -> Optional[PublicChatSession]:
        """Get a session by ID."""
        with get_engine().connect() as conn:
            row = conn.execute(
                select(public_chat_sessions).where(public_chat_sessions.c.id == session_id)
            ).mappings().first()
            return self._row_to_session(row) if row else None

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        cost: Optional[float] = None,
        sender_email: Optional[str] = None,
        sender_label: Optional[str] = None,
        gate_hold: Optional[str] = None,
    ) -> PublicChatMessage:
        """
        Add a message to a session and update session stats.

        Args:
            session_id: The chat session ID
            role: 'user' or 'assistant'
            content: Message content
            cost: Optional cost for assistant messages
            sender_email: Verified email of the speaker (#903) — nullable; drives
                sender-filtered per-user memory summarization. Assistant/DM/web
                messages leave it null.
            sender_label: Display label for attributed history replay (#903) —
                e.g. ``"John Smith (@johndoe)"`` for a channel user, agent name
                for the assistant. Null falls back to a role label.
            gate_hold: trinity#3402 — set when the row must never be replayed to
                the agent (``GATE_HOLD_NAMED`` for a message naming a gated
                skill, written before the gate decides).

        Returns:
            PublicChatMessage model
        """
        with get_engine().begin() as conn:
            # Create message
            message_id = secrets.token_urlsafe(16)
            now = utc_now_iso()

            conn.execute(
                insert(public_chat_messages).values(
                    id=message_id,
                    session_id=session_id,
                    role=role,
                    content=content,
                    timestamp=now,
                    cost=cost,
                    sender_email=sender_email,
                    sender_label=sender_label,
                    gate_hold=gate_hold,
                )
            )

            # Update session stats
            conn.execute(
                update(public_chat_sessions)
                .where(public_chat_sessions.c.id == session_id)
                .values(
                    last_message_at=now,
                    message_count=public_chat_sessions.c.message_count + 1,
                    total_cost=public_chat_sessions.c.total_cost + (cost or 0),
                )
            )

            # Return the created message
            row = conn.execute(
                select(public_chat_messages).where(public_chat_messages.c.id == message_id)
            ).mappings().first()
            return self._row_to_message(row)

    def get_session_messages(
        self,
        session_id: str,
        limit: int = 20,
        sender_email: Optional[str] = None,
        include_held: bool = False,
    ) -> List[PublicChatMessage]:
        """
        Get messages for a session, ordered oldest-first for context building.

        Args:
            session_id: The chat session ID
            limit: Maximum number of messages to return
            sender_email: When set, only that speaker's messages (#903) — used by
                the MEM-001 summarizer so a shared thread never feeds one user's
                turns into another user's memory.
            include_held: see ``get_recent_messages``.

        Returns:
            List of messages, oldest first
        """
        conditions = self._conditions(session_id, sender_email, include_held)
        with get_engine().connect() as conn:
            rows = conn.execute(
                select(public_chat_messages)
                .where(and_(*conditions))
                .order_by(public_chat_messages.c.timestamp.asc())
                .limit(limit)
            ).mappings().all()
            return [self._row_to_message(row) for row in rows]

    def get_recent_messages(
        self,
        session_id: str,
        limit: int = 20,
        sender_email: Optional[str] = None,
        since: Optional[str] = None,
        include_held: bool = False,
    ) -> List[PublicChatMessage]:
        """
        Get the most recent N messages, ordered for display (oldest first).
        Uses subquery to get the most recent, then orders ascending.

        Args:
            sender_email: When set, only that speaker's messages (#903) — the
                MEM-001 summarizer passes the current user's email so a shared
                channel thread never leaks another participant's turns into
                their memory.
            since: When set, only rows at or after this ``utc_now_iso()``-shaped
                cutoff (ent#600 — the group-context rolling window). Build it
                with ``iso_cutoff()``; ``timestamp`` is an ISO-Z TEXT column,
                so the comparison is lexicographic (Invariant #16).
            include_held: trinity#3402 — rows with a ``gate_hold`` (a gated
                request that did not run as itself, or the platform's answer to
                one) are left out unless this is True. Every prompt builder
                reads through here and gets the default; only a reader a PERSON
                sees (the visitor's own history) asks for them.
        """
        conditions = self._conditions(session_id, sender_email, include_held)
        if since is not None:
            conditions.append(public_chat_messages.c.timestamp >= since)
        with get_engine().connect() as conn:
            # Get the most recent N messages, then reverse for chronological order
            recent = (
                select(public_chat_messages)
                .where(and_(*conditions))
                .order_by(public_chat_messages.c.timestamp.desc())
                .limit(limit)
                .subquery()
            )
            rows = conn.execute(
                select(recent).order_by(recent.c.timestamp.asc())
            ).mappings().all()
            return [self._row_to_message(row) for row in rows]

    @staticmethod
    def _conditions(session_id: str, sender_email: Optional[str], include_held: bool) -> list:
        conditions = [public_chat_messages.c.session_id == session_id]
        if sender_email is not None:
            conditions.append(public_chat_messages.c.sender_email == sender_email)
        if not include_held:
            conditions.append(public_chat_messages.c.gate_hold.is_(None))
        return conditions

    def mark_messages_held(self, message_ids: List[str], gate_hold: str) -> int:
        """Mark rows the skill gate stopped (trinity#3402) — the request id or
        ``refused:<code>``. A verdict overwrites only an unmarked row or
        ``GATE_HOLD_NAMED``, never an earlier verdict. Returns the rows marked."""
        ids = [i for i in (message_ids or []) if i]
        if not ids:
            return 0
        with get_engine().begin() as conn:
            result = conn.execute(
                update(public_chat_messages)
                .where(and_(
                    public_chat_messages.c.id.in_(ids),
                    or_(public_chat_messages.c.gate_hold.is_(None),
                        public_chat_messages.c.gate_hold == GATE_HOLD_NAMED),
                ))
                .values(gate_hold=gate_hold)
            )
            return result.rowcount or 0

    def prune_session(self, session_id: str, keep: int) -> int:
        """Delete every message of a session except the newest ``keep`` (ent#600).

        Bounds a Telegram group session, which now records every message the
        bot can see, not just turns. ``message_count`` on the session row is
        deliberately left alone — it is the lifetime count, and the sessions
        UI reads it as such. Returns the number of rows deleted.
        """
        if keep <= 0:
            return 0
        newest = (
            select(public_chat_messages.c.id)
            .where(public_chat_messages.c.session_id == session_id)
            .order_by(public_chat_messages.c.timestamp.desc())
            .limit(keep)
        )
        with get_engine().begin() as conn:
            result = conn.execute(
                delete(public_chat_messages).where(
                    and_(
                        public_chat_messages.c.session_id == session_id,
                        public_chat_messages.c.id.not_in(newest),
                    )
                )
            )
            return result.rowcount or 0

    def clear_sessions_by_identifier(
        self, link_id: str, identifier_type: str, session_identifier: str,
    ) -> int:
        """Delete every session (and its messages) keyed ``session_identifier``
        or ``session_identifier:topic:<n>`` for one agent/channel (ent#600).

        A Telegram group's conversation lives in one session per chat, plus one
        per forum topic; turning the group's context off deletes all of them.
        Returns the number of sessions deleted.
        """
        ids = select(public_chat_sessions.c.id).where(
            and_(
                public_chat_sessions.c.link_id == link_id,
                public_chat_sessions.c.identifier_type == identifier_type,
                or_(
                    public_chat_sessions.c.session_identifier == session_identifier,
                    public_chat_sessions.c.session_identifier.startswith(
                        f"{session_identifier}:topic:", autoescape=True
                    ),
                ),
            )
        )
        with get_engine().begin() as conn:
            session_ids = [r[0] for r in conn.execute(ids).all()]
            if not session_ids:
                return 0
            conn.execute(
                delete(public_chat_messages).where(
                    public_chat_messages.c.session_id.in_(session_ids)
                )
            )
            result = conn.execute(
                delete(public_chat_sessions).where(
                    public_chat_sessions.c.id.in_(session_ids)
                )
            )
            return result.rowcount or 0

    def clear_session(self, session_id: str) -> bool:
        """
        Delete a session and all its messages (cascade).

        Returns:
            True if session was deleted, False if not found
        """
        with get_engine().begin() as conn:
            # Delete messages first (FK constraint)
            conn.execute(
                delete(public_chat_messages).where(
                    public_chat_messages.c.session_id == session_id
                )
            )

            # Delete session
            result = conn.execute(
                delete(public_chat_sessions).where(
                    public_chat_sessions.c.id == session_id
                )
            )
            deleted = result.rowcount > 0

        return deleted

    def build_context_prompt(
        self,
        session_id: str,
        new_message: str,
        max_turns: int = 10
    ) -> str:
        """
        Build a prompt with conversation history for context injection.

        Args:
            session_id: The chat session ID
            new_message: The new user message to append
            max_turns: Maximum number of previous exchanges (user+assistant pairs)

        Returns:
            Formatted prompt with history and new message, prefixed with public mode header
        """
        # Get recent messages (max_turns * 2 to get pairs)
        messages = self.get_recent_messages(session_id, limit=max_turns * 2)

        # Start with public link mode header
        parts = [PUBLIC_LINK_MODE_HEADER, ""]

        if messages:
            # Add conversation history
            parts.append("Previous conversation:")
            for msg in messages:
                # #903: attribute each turn by its stored sender_label so a
                # multi-participant thread replays as `Alice:` / `Bob:` rather
                # than a flat `User:`. Falls back to the role label for null
                # senders (web/DM turns and pre-migration rows).
                if msg.sender_label:
                    speaker = msg.sender_label
                elif msg.role == "user":
                    speaker = "User"
                else:
                    speaker = "Assistant"
                parts.append(f"{speaker}: {msg.content}")
            parts.append("")

        # Add current message
        parts.append("Current message:")
        parts.append(f"User: {new_message}")

        return "\n".join(parts)

    def delete_link_sessions(self, link_id: str) -> int:
        """
        Delete all sessions for a public link (cascade on link deletion).

        Returns:
            Number of sessions deleted
        """
        with get_engine().begin() as conn:
            # Get session IDs first
            session_ids = [
                row[0]
                for row in conn.execute(
                    select(public_chat_sessions.c.id).where(
                        public_chat_sessions.c.link_id == link_id
                    )
                ).all()
            ]

            # Delete messages for all sessions
            for session_id in session_ids:
                conn.execute(
                    delete(public_chat_messages).where(
                        public_chat_messages.c.session_id == session_id
                    )
                )

            # Delete sessions
            result = conn.execute(
                delete(public_chat_sessions).where(
                    public_chat_sessions.c.link_id == link_id
                )
            )
            deleted = result.rowcount

        return deleted
