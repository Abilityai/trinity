"""
Agent sharing database operations.

Handles share/unshare agents by email, share lookups, and permission checks.
"""

from datetime import datetime
from typing import Optional, List, Tuple

from sqlalchemy import select, insert, update, delete, and_, func
from sqlalchemy.exc import IntegrityError

from ..engine import get_engine
from ..tables import (
    agent_sharing, access_requests, users,
    agent_ownership, agent_permissions, agent_peer_skill_grants,
)
from db_models import AgentShare
from utils import request_memo
from utils.helpers import utc_now_iso


class SharingMixin:
    """Mixin for agent sharing operations. Requires self._user_ops and ownership methods."""

    @staticmethod
    def proactive_consent_state(value) -> str:
        """`agent_sharing.allow_proactive` as a statement (trinity-enterprise#817).

        NULL = never asked, 0 = declined, 1 = consented. Only `consented` lets
        an agent send unprompted; the other two are equally "no", and they are
        told apart only so a person can see whether anyone ever asked.
        """
        if value is None:
            return "not_asked"
        return "consented" if int(value) == 1 else "declined"

    @staticmethod
    def _row_to_agent_share(row) -> AgentShare:
        """Convert an agent_sharing row to an AgentShare model."""
        return AgentShare(
            id=row["id"],
            agent_name=row["agent_name"],
            shared_with_email=row["shared_with_email"],
            shared_by_id=row["shared_by_id"],
            shared_by_email=row["shared_by_email"] or "unknown",
            created_at=datetime.fromisoformat(row["created_at"]),
            allow_proactive=bool(row["allow_proactive"]) if "allow_proactive" in row.keys() else False,
            proactive_consent=SharingMixin.proactive_consent_state(
                row["allow_proactive"] if "allow_proactive" in row.keys() else None),
        )

    def share_agent(self, agent_name: str, owner_username: str, share_with_email: str) -> Optional[AgentShare]:
        """
        Share an agent with another user by email.
        - Validates owner has permission to share
        - Creates sharing record with email (user doesn't need to exist yet)
        - Clears any stale pending access_requests row for the same email+agent
          so the owner's "Pending Access Requests" list reflects reality (#446).
        - Returns share details or None if failed
        """
        # Get owner and validate permission
        owner = self._user_ops.get_user_by_username(owner_username)
        if not owner:
            return None

        # Check if user can share (owner or admin)
        if not self.can_user_share_agent(owner_username, agent_name):
            return None

        normalized_email = (share_with_email or "").strip().lower()
        if not normalized_email:
            return None

        # An owner's agents are already on their roster, so sharing one with
        # its owner is redundant. Compare against the agent's OWNER, not the
        # caller: a non-owner admin adding themselves is the only way the
        # agent reaches their Workspace (#4666).
        agent_owner_email = self.get_agent_owner_email(agent_name)
        if agent_owner_email and agent_owner_email == normalized_email:
            return None

        now = utc_now_iso()

        try:
            with get_engine().begin() as conn:
                result = conn.execute(
                    insert(agent_sharing).values(
                        agent_name=agent_name,
                        shared_with_email=normalized_email,
                        shared_by_id=owner["id"],
                        created_at=now,
                        # ent#817: nobody has been asked yet — NULL, not the
                        # column's legacy DEFAULT 0, which reads as "declined".
                        allow_proactive=None,
                    )
                )
                # #446: once the email is on the allow-list, any pending access
                # request for the same (agent, email) is stale — drop it so the
                # owner's Pending list doesn't double-prompt them.
                conn.execute(
                    delete(access_requests).where(
                        and_(
                            access_requests.c.agent_name == agent_name,
                            access_requests.c.email == normalized_email,
                            access_requests.c.status == "pending",
                        )
                    )
                )
                share_id = result.inserted_primary_key[0]

            return AgentShare(
                id=share_id,
                agent_name=agent_name,
                shared_with_email=normalized_email,
                shared_by_id=owner["id"],
                shared_by_email=owner.get("email") or owner.get("username") or "unknown",
                created_at=datetime.fromisoformat(now)
            )
        except IntegrityError:
            # Already shared with this email
            return None

    def unshare_agent(self, agent_name: str, owner_username: str, share_with_email: str) -> bool:
        """Remove sharing access for an email (and the edges that rested on it,
        see `unshare_agent_withdrawing_edges`)."""
        removed, _ = self.unshare_agent_withdrawing_edges(agent_name, owner_username, share_with_email)
        return removed

    def unshare_agent_withdrawing_edges(
        self, agent_name: str, owner_username: str, share_with_email: str
    ) -> Tuple[bool, List[str]]:
        """Remove sharing access for an email; return ``(removed, withdrawn)``.

        In the same transaction, every permission edge ``X -> agent_name`` whose
        source X is owned by the account behind the email is deleted, with its
        per-skill grants (core-agent.md §9.3 FR-3): those edges were granted on
        the strength of this share. An account that can still open the agent
        without it (an admin, or its owner) keeps them. Soft-deleted agents of
        the account are included, so a recovered agent does not bring one back.
        ``withdrawn`` is the sorted list of source agents whose edge went.
        """
        # Validate permission
        if not self.can_user_share_agent(owner_username, agent_name):
            return False, []

        email = share_with_email.lower()
        person = self._user_ops.get_user_by_email(email)
        owner = self.get_agent_owner(agent_name)
        keeps_edges = (
            person is None
            or person.get("role") == "admin"
            or bool(owner and owner.get("owner_username") == person.get("username"))
        )

        with get_engine().begin() as conn:
            result = conn.execute(
                delete(agent_sharing).where(
                    and_(
                        agent_sharing.c.agent_name == agent_name,
                        agent_sharing.c.shared_with_email == email,
                    )
                )
            )
            if result.rowcount == 0:
                return False, []
            if keeps_edges:
                return True, []

            owned = select(agent_ownership.c.agent_name).where(
                agent_ownership.c.owner_id == person["id"])
            withdrawn = sorted(
                row["source_agent"] for row in conn.execute(
                    select(agent_permissions.c.source_agent).where(and_(
                        agent_permissions.c.target_agent == agent_name,
                        agent_permissions.c.source_agent.in_(owned),
                    ))
                ).mappings()
            )
            if withdrawn:
                conn.execute(delete(agent_permissions).where(and_(
                    agent_permissions.c.target_agent == agent_name,
                    agent_permissions.c.source_agent.in_(withdrawn),
                )))
                # ent#662: a per-skill grant rides on its edge — it goes with it.
                conn.execute(delete(agent_peer_skill_grants).where(and_(
                    agent_peer_skill_grants.c.target_agent == agent_name,
                    agent_peer_skill_grants.c.caller_agent.in_(withdrawn),
                )))
            return True, withdrawn

    def get_agent_shares(self, agent_name: str) -> List[AgentShare]:
        """Get all emails an agent is shared with."""
        stmt = (
            select(
                agent_sharing.c.id,
                agent_sharing.c.agent_name,
                agent_sharing.c.shared_with_email,
                agent_sharing.c.shared_by_id,
                agent_sharing.c.created_at,
                agent_sharing.c.allow_proactive,
                func.coalesce(users.c.email, users.c.username).label("shared_by_email"),
            )
            .select_from(
                agent_sharing.join(users, agent_sharing.c.shared_by_id == users.c.id)
            )
            .where(agent_sharing.c.agent_name == agent_name)
            .order_by(agent_sharing.c.created_at.desc())
        )
        with get_engine().connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [self._row_to_agent_share(row) for row in rows]

    def get_agent_operator_access(self, agent_name: str) -> List[dict]:
        """Operator (Trinity-user) access grants for an agent — the #17 Access tab.

        Resolves each ``agent_sharing`` allow-list email against ``users`` (the
        grantee, lower-cased on both sides). A resolved row is an **active
        operator** (username/role/last-active surfaced); an unresolved email is a
        **pending** invite (allow-listed but no account yet). Drawing this line on
        the read path is what this issue owns. The strict client-vs-operator split
        (non-user emails → a dedicated client roster) belongs to the Sharing-side
        redesign (#18/#20), so all grants stay visible here for now.
        """
        stmt = (
            select(
                agent_sharing.c.shared_with_email,
                agent_sharing.c.created_at,
                agent_sharing.c.allow_proactive,
                users.c.username,
                users.c.role,
                users.c.last_login,
            )
            .select_from(
                agent_sharing.outerjoin(
                    users,
                    func.lower(users.c.email)
                    == func.lower(agent_sharing.c.shared_with_email),
                )
            )
            .where(agent_sharing.c.agent_name == agent_name)
            .order_by(agent_sharing.c.created_at.desc())
        )
        with get_engine().connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        out: List[dict] = []
        for r in rows:
            resolved = r["username"] is not None
            out.append({
                "email": r["shared_with_email"],
                "username": r["username"],
                "role": r["role"],
                "last_active": r["last_login"],
                "status": "active" if resolved else "pending",
                "allow_proactive": bool(r["allow_proactive"]),
                "proactive_consent": self.proactive_consent_state(r["allow_proactive"]),
            })
        return out

    def get_shared_agents(self, username: str) -> List[str]:
        """Get all agent names shared with a user (by their email)."""
        user = self._user_ops.get_user_by_username(username)
        if not user:
            return []

        user_email = user.get("email")
        if not user_email:
            return []

        stmt = select(agent_sharing.c.agent_name).where(
            agent_sharing.c.shared_with_email == user_email.lower()
        )
        with get_engine().connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [row["agent_name"] for row in rows]

    def get_agents_shared_with_email(self, email: str) -> List[str]:
        """Every agent name directly shared with this email (#848).

        Email-keyed counterpart of ``get_shared_agents`` (which is username-keyed
        and therefore needs an existing ``users`` row). MCP inline auth (#848)
        must answer "is this address known to Trinity / what can it reach"
        BEFORE any user account exists, so it cannot go through the username
        path. Same defensive normalization as the other email-keyed lookups
        (#446): strip + lowercase at the boundary.
        """
        normalized = (email or "").strip().lower()
        if not normalized:
            return []
        stmt = select(agent_sharing.c.agent_name).where(
            agent_sharing.c.shared_with_email == normalized
        )
        with get_engine().connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [row["agent_name"] for row in rows]

    def is_agent_shared_with_email(self, agent_name: str, email: str) -> bool:
        """Check if an agent is shared with the given email directly."""
        normalized = (email or "").strip().lower()
        if not normalized:
            return False
        stmt = select(agent_sharing.c.id).where(
            and_(
                agent_sharing.c.agent_name == agent_name,
                agent_sharing.c.shared_with_email == normalized,
            )
        )
        with get_engine().connect() as conn:
            return conn.execute(stmt).first() is not None

    def email_has_agent_access(self, agent_name: str, email: str) -> bool:
        """Cross-channel access check (Issue #311).

        Returns True when the email is owner, admin, or in agent_sharing for
        the given agent. Used by the channel router gate. Defensive
        normalization (#446): strip + lowercase at the boundary so
        mixed-case session emails can't bypass the allow-list match.
        """
        normalized = (email or "").strip().lower()
        if not normalized:
            return False
        user = self._user_ops.get_user_by_email(normalized)
        # ent#720: a suspended account reaches nothing by channel either. The
        # web path refuses it in `get_current_user`; the channel gates (Telegram,
        # WhatsApp, the MCP inline redeemer) come here instead, and used to skip
        # the check — a share to a suspended person's address kept working.
        if user and user.get("suspended_at"):
            return False
        if user:
            if user.get("role") == "admin":
                return True
            owner = self.get_agent_owner(agent_name)
            if owner and owner["owner_username"] == user["username"]:
                return True
        return self.is_agent_shared_with_email(agent_name, normalized)

    @request_memo.memoized_method
    def is_agent_shared_with_user(self, agent_name: str, username: str) -> bool:
        """Check if an agent is shared with a specific user (by their email)."""
        user = self._user_ops.get_user_by_username(username)
        if not user:
            return False

        user_email = user.get("email")
        if not user_email:
            return False

        stmt = select(agent_sharing.c.id).where(
            and_(
                agent_sharing.c.agent_name == agent_name,
                agent_sharing.c.shared_with_email == user_email.lower(),
            )
        )
        with get_engine().connect() as conn:
            return conn.execute(stmt).first() is not None

    def agents_shared_with_user(self, agent_names, username: str) -> set:
        """Which of `agent_names` are shared with `username`, in ONE query
        (#4671) — the batch form of `is_agent_shared_with_user`, matched the
        same way. Inside a `request_memo.scope()` it also answers the
        per-agent read for the rest of the scope."""
        names = [n for n in dict.fromkeys(agent_names or []) if isinstance(n, str) and n]
        user = self._user_ops.get_user_by_username(username)
        user_email = (user or {}).get("email")
        shared: set = set()
        if names and user_email:
            stmt = select(agent_sharing.c.agent_name).where(
                and_(
                    agent_sharing.c.agent_name.in_(names),
                    agent_sharing.c.shared_with_email == user_email.lower(),
                )
            )
            with get_engine().connect() as conn:
                shared = {row[0] for row in conn.execute(stmt)}
        for name in names:
            self.is_agent_shared_with_user.prime(name, username, value=name in shared)
        return shared

    def get_agent_owner_email(self, agent_name: str) -> Optional[str]:
        """The agent owner's email, stripped and lowercased, or None."""
        owner = self.get_agent_owner(agent_name)
        if not owner:
            return None
        user = self._user_ops.get_user_by_username(owner["owner_username"])
        email = ((user or {}).get("email") or "").strip().lower()
        return email or None

    def share_pairs(self, agent_names, emails) -> set:
        """Which `(agent_name, email)` pairs among `agent_names` × `emails` are
        shares, in ONE query (trinity-enterprise#1623: a fleet schedule read
        says whether each creator can still open each agent). Emails are
        matched lowercased, as every share is stored."""
        names = [n for n in dict.fromkeys(agent_names or []) if isinstance(n, str) and n]
        addresses = [e.lower() for e in dict.fromkeys(emails or []) if isinstance(e, str) and e]
        if not names or not addresses:
            return set()
        stmt = select(agent_sharing.c.agent_name, agent_sharing.c.shared_with_email).where(
            and_(
                agent_sharing.c.agent_name.in_(names),
                agent_sharing.c.shared_with_email.in_(addresses),
            )
        )
        with get_engine().connect() as conn:
            return {(row[0], row[1]) for row in conn.execute(stmt)}

    def can_user_share_agent(self, username: str, agent_name: str) -> bool:
        """Check if a user can share an agent (only owner or admin)."""
        user = self._user_ops.get_user_by_username(username)
        if not user:
            return False

        if user["role"] == "admin":
            return True

        owner = self.get_agent_owner(agent_name)
        return owner and owner["owner_username"] == username

    def delete_agent_shares(self, agent_name: str) -> int:
        """Delete all sharing records for an agent (when agent is deleted)."""
        with get_engine().begin() as conn:
            result = conn.execute(
                delete(agent_sharing).where(agent_sharing.c.agent_name == agent_name)
            )
            return result.rowcount

    # =========================================================================
    # Proactive Messaging (Issue #321)
    # =========================================================================

    def can_agent_message_email(self, agent_name: str, email: str) -> bool:
        """Check if agent is authorized to send proactive messages to this email.

        Authorization requires:
        1. User is in agent_sharing for this agent AND allow_proactive = 1
        2. OR user is the owner of the agent (always allowed)
        """
        if not email:
            return False

        # Check if owner
        owner = self.get_agent_owner(agent_name)
        if owner:
            owner_user = self._user_ops.get_user_by_username(owner["owner_username"])
            if owner_user and (owner_user.get("email") or "").lower() == email.lower():
                return True

        # Check sharing with allow_proactive flag
        stmt = select(agent_sharing.c.id).where(
            and_(
                agent_sharing.c.agent_name == agent_name,
                agent_sharing.c.shared_with_email == email.lower(),
                agent_sharing.c.allow_proactive == 1,
            )
        )
        with get_engine().connect() as conn:
            return conn.execute(stmt).first() is not None

    def set_allow_proactive(
        self, agent_name: str, email: str, allow: bool, setter_username: str
    ) -> bool:
        """Update allow_proactive flag for a sharing record.

        Only the owner or admin can modify this flag.
        Returns True if updated, False if not authorized or share not found.
        """
        if not self.can_user_share_agent(setter_username, agent_name):
            return False

        with get_engine().begin() as conn:
            result = conn.execute(
                update(agent_sharing)
                .where(
                    and_(
                        agent_sharing.c.agent_name == agent_name,
                        agent_sharing.c.shared_with_email == email.lower(),
                    )
                )
                .values(allow_proactive=1 if allow else 0)
            )
            return result.rowcount > 0

    def get_proactive_enabled_shares(self, agent_name: str) -> List[str]:
        """Get all emails that have opted in to receive proactive messages from this agent."""
        stmt = select(agent_sharing.c.shared_with_email).where(
            and_(
                agent_sharing.c.agent_name == agent_name,
                agent_sharing.c.allow_proactive == 1,
            )
        )
        with get_engine().connect() as conn:
            return [row[0] for row in conn.execute(stmt).all()]
