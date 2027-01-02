"""
Agent-to-agent permissions database operations.

Phase 9.10: Centralized permission system controlling which agents
can communicate with other agents.

Converted from raw sqlite3 to SQLAlchemy Core (#300) so it runs unchanged on
both SQLite and PostgreSQL. Queries are built from the ``agent_permissions``
table in ``db/tables.py`` (dialect-agnostic expressions, no ``?`` placeholders),
and the engine is resolved via ``db/engine.py``. The public API of
``PermissionOperations`` is unchanged.
"""

import logging
from datetime import datetime
from typing import Iterable, Optional, List

from sqlalchemy import select, insert, delete, and_
from sqlalchemy.exc import IntegrityError

from .engine import get_engine
from .tables import agent_permissions, agent_peer_skill_grants
from db_models import AgentPermission
from utils.helpers import utc_now_iso

logger = logging.getLogger(__name__)


class OwnerBoundUnreadable(Exception):
    """The owner bound on an edge could not be read (trinity#5380).

    Raised by the ``read_*`` forms below, with the read error as ``__cause__``.
    It is neither "usable" nor "unusable": the caller decides what an unknown
    means for it. The use gates call `owner_can_use_edge` /
    `owner_usable_targets`, which turn it into "no".
    """


class PermissionOperations:
    """Agent-to-agent permission database operations."""

    def __init__(self, user_ops, agent_ops):
        """Initialize with references to user and agent operations."""
        self._user_ops = user_ops
        self._agent_ops = agent_ops

    @staticmethod
    def _row_to_permission(row) -> AgentPermission:
        """Convert a permission row to an AgentPermission model."""
        return AgentPermission(
            id=row["id"],
            source_agent=row["source_agent"],
            target_agent=row["target_agent"],
            created_at=datetime.fromisoformat(row["created_at"]),
            created_by=row["created_by"]
        )

    # =========================================================================
    # Permission CRUD Operations
    # =========================================================================

    def get_permitted_agents(self, source_agent: str) -> List[str]:
        """
        Get list of agent names that source_agent is permitted to call.

        Returns list of target agent names.
        """
        stmt = (
            select(agent_permissions.c.target_agent)
            .where(agent_permissions.c.source_agent == source_agent)
            .order_by(agent_permissions.c.target_agent)
        )
        with get_engine().connect() as conn:
            return [row["target_agent"] for row in conn.execute(stmt).mappings()]

    def get_all_permission_edges(self, accessible_agents: Optional[set] = None) -> List[dict]:
        """
        Get all permission edges for graph visualization (bulk endpoint).

        Args:
            accessible_agents: Optional set of agent names to filter by.
                              If provided (even empty), only returns edges
                              where BOTH source and target are in the set;
                              None returns every edge.

        Returns list of {"source": str, "target": str} dicts.
        """
        stmt = select(
            agent_permissions.c.source_agent,
            agent_permissions.c.target_agent,
        )

        if accessible_agents is not None:
            # Filter at SQL level to avoid info leakage
            agent_list = list(accessible_agents)
            stmt = stmt.where(
                and_(
                    agent_permissions.c.source_agent.in_(agent_list),
                    agent_permissions.c.target_agent.in_(agent_list),
                )
            )

        stmt = stmt.order_by(
            agent_permissions.c.source_agent,
            agent_permissions.c.target_agent,
        )

        with get_engine().connect() as conn:
            return [
                {"source": row["source_agent"], "target": row["target_agent"]}
                for row in conn.execute(stmt).mappings()
            ]

    def get_permission_details(self, source_agent: str) -> List[AgentPermission]:
        """
        Get full permission details for an agent.

        Returns list of AgentPermission objects.
        """
        stmt = (
            select(
                agent_permissions.c.id,
                agent_permissions.c.source_agent,
                agent_permissions.c.target_agent,
                agent_permissions.c.created_at,
                agent_permissions.c.created_by,
            )
            .where(agent_permissions.c.source_agent == source_agent)
            .order_by(agent_permissions.c.target_agent)
        )
        with get_engine().connect() as conn:
            return [self._row_to_permission(row) for row in conn.execute(stmt).mappings()]

    def is_permitted(self, source_agent: str, target_agent: str) -> bool:
        """
        Check if source_agent is permitted to call target_agent.

        Returns True if permission exists.
        """
        stmt = select(agent_permissions.c.id).where(
            and_(
                agent_permissions.c.source_agent == source_agent,
                agent_permissions.c.target_agent == target_agent,
            )
        )
        with get_engine().connect() as conn:
            return conn.execute(stmt).first() is not None

    # =========================================================================
    # The owner bound on an edge (trinity#4577)
    # =========================================================================
    # An edge S -> T has an effect only while S's owner can open T: the
    # backend's use gate and an agent key's fleet view have always bounded it
    # that way (trinity-enterprise#629, #872). Every other reader of an edge —
    # the MCP fence's `/reach`, shared folders, event subscriptions, metric
    # eligibility, the peer-skill warning, the prompt's collaborators line, and
    # the Permissions tab — asks here, so the edge means one thing everywhere.
    # The bound never touches the row: restore the owner's access and it works.
    # (Ending a share is different: it deletes the edges that rested on it,
    # core-agent.md §9.3 FR-3.)

    def _recorded_owner(self, agent_name: str) -> Optional[str]:
        row = self._agent_ops.get_agent_owner(agent_name)
        return row.get("owner_username") if row else None

    def owner_can_use_edge(self, source_agent: str, target_agent: str,
                           owner_username: Optional[str] = None, *,
                           unknown_raises: bool = False) -> bool:
        """May an edge `source_agent` -> `target_agent` have an effect?

        Itself: yes. A target with no live ownership row: no. Otherwise the
        answer is `can_user_access_agent(owner, target)` — the gate's own
        predicate — where `owner` is `owner_username` when given (the `/reach`
        answer for an agent's own key passes the key's user, so it predicts the
        gate for that key) and the source's recorded owner otherwise; a source
        with no owner is no. Fails closed: any read error is no.

        ``unknown_raises`` (trinity#5380; call it as `read_owner_bound`): a read
        error raises `OwnerBoundUnreadable` instead, for a reader whose "no"
        takes something away (the shared-folder accessors). The use gates keep
        the default.
        """
        if not source_agent or not target_agent:
            return False
        if target_agent == source_agent:
            return True
        try:
            if self._agent_ops.get_agent_owner(target_agent) is None:
                return False
            owner = owner_username or self._recorded_owner(source_agent)
            if not owner:
                return False
            return bool(self._agent_ops.can_user_access_agent(owner, target_agent))
        except Exception as e:
            if unknown_raises:
                raise OwnerBoundUnreadable(f"{source_agent} -> {target_agent}") from e
            # Fails closed, so this line is what tells a read error from a
            # real "no": it carries the exception.
            logger.warning("[#4577] owner bound %s -> %s could not be read (%s: %s); treating as unusable",
                           source_agent, target_agent, type(e).__name__, e, exc_info=True)
            return False

    def read_owner_bound(self, source_agent: str, target_agent: str,
                         owner_username: Optional[str] = None) -> bool:
        """`owner_can_use_edge`, but a read error raises `OwnerBoundUnreadable`
        (with the read error as its cause) instead of reading as no."""
        return self.owner_can_use_edge(source_agent, target_agent, owner_username,
                                       unknown_raises=True)

    def read_owner_usable_targets(self, source_agent: str, target_agents: Iterable[str],
                                  owner_username: Optional[str] = None) -> set:
        """The batch form of `read_owner_bound`: which of `target_agents` an
        edge from `source_agent` may use. A fixed number of queries however
        many names (two owner reads, two user reads, one share read). A read
        error raises `OwnerBoundUnreadable` (trinity#5380)."""
        names = [n for n in dict.fromkeys(target_agents or []) if isinstance(n, str) and n]
        usable = {source_agent} & set(names)
        rest = [n for n in names if n != source_agent]
        if not source_agent or not rest:
            return usable
        try:
            owner = owner_username or self._recorded_owner(source_agent)
            user = self._user_ops.get_user_by_username(owner) if owner else None
            if not user:
                return usable
            owners = self._agent_ops.get_agent_owners(rest)
            live = [n for n in rest if owners.get(n)]
            if user.get("role") == "admin":
                return usable | set(live)
            owned = {n for n in live if owners[n].get("owner_username") == owner}
            shared = self._agent_ops.agents_shared_with_user(
                [n for n in live if n not in owned], owner)
            return usable | owned | (set(shared) & set(live))
        except Exception as e:
            raise OwnerBoundUnreadable(f"{source_agent} -> {len(rest)} agents") from e

    def owner_usable_targets(self, source_agent: str, target_agents: Iterable[str],
                             owner_username: Optional[str] = None) -> set:
        """The use gates' form of `read_owner_usable_targets`: fails closed, so
        on a read error only the source itself is usable."""
        target_agents = list(target_agents or [])
        try:
            return self.read_owner_usable_targets(source_agent, target_agents, owner_username)
        except OwnerBoundUnreadable as e:
            cause = e.__cause__
            logger.warning("[#4577] owner bound for %s could not be read (%s: %s); treating its edges as unusable",
                           source_agent, type(cause).__name__, cause, exc_info=cause)
            return {source_agent} & {n for n in target_agents if isinstance(n, str) and n}

    def add_permission(self, source_agent: str, target_agent: str, created_by: str) -> Optional[AgentPermission]:
        """
        Add permission for source_agent to call target_agent.

        Returns the created permission or None if it already exists.
        """
        now = utc_now_iso()

        try:
            with get_engine().begin() as conn:
                result = conn.execute(
                    insert(agent_permissions).values(
                        source_agent=source_agent,
                        target_agent=target_agent,
                        created_at=now,
                        created_by=created_by,
                    )
                )
                new_id = result.inserted_primary_key[0]
        except IntegrityError:
            # Permission already exists
            return None

        return AgentPermission(
            id=new_id,
            source_agent=source_agent,
            target_agent=target_agent,
            created_at=datetime.fromisoformat(now),
            created_by=created_by
        )

    def remove_permission(self, source_agent: str, target_agent: str) -> bool:
        """
        Remove permission for source_agent to call target_agent.

        Returns True if a permission was removed.
        """
        stmt = delete(agent_permissions).where(
            and_(
                agent_permissions.c.source_agent == source_agent,
                agent_permissions.c.target_agent == target_agent,
            )
        )
        with get_engine().begin() as conn:
            result = conn.execute(stmt)
            # ent#662: a per-skill grant rides on its edge — it goes with it.
            conn.execute(delete(agent_peer_skill_grants).where(and_(
                agent_peer_skill_grants.c.caller_agent == source_agent,
                agent_peer_skill_grants.c.target_agent == target_agent,
            )))
            return result.rowcount > 0

    def set_permissions(self, source_agent: str, target_agents: List[str], created_by: str) -> int:
        """
        Set permissions for source_agent (full replacement).

        Removes all existing permissions and adds new ones.
        Returns the number of permissions set.
        """
        now = utc_now_iso()

        with get_engine().begin() as conn:
            # Remove all existing permissions for this source
            conn.execute(
                delete(agent_permissions).where(
                    agent_permissions.c.source_agent == source_agent
                )
            )
            # ent#662: grants on the edges this replace drops go with them.
            conn.execute(delete(agent_peer_skill_grants).where(and_(
                agent_peer_skill_grants.c.caller_agent == source_agent,
                agent_peer_skill_grants.c.target_agent.not_in(list(target_agents)),
            )))

            # Add new permissions
            for target in target_agents:
                if target != source_agent:  # Can't permit self
                    sp = conn.begin_nested()
                    try:
                        conn.execute(
                            insert(agent_permissions).values(
                                source_agent=source_agent,
                                target_agent=target,
                                created_at=now,
                                created_by=created_by,
                            )
                        )
                        sp.commit()
                    except IntegrityError:
                        sp.rollback()  # Skip duplicates

            return len(target_agents)

    def delete_agent_permissions(self, agent_name: str) -> int:
        """
        Delete all permissions involving an agent (when agent is deleted).

        Removes permissions where agent is source OR target.
        Returns total number of permissions deleted.
        """
        with get_engine().begin() as conn:
            # Delete where agent is source
            source_result = conn.execute(
                delete(agent_permissions).where(
                    agent_permissions.c.source_agent == agent_name
                )
            )
            source_count = source_result.rowcount

            # Delete where agent is target
            target_result = conn.execute(
                delete(agent_permissions).where(
                    agent_permissions.c.target_agent == agent_name
                )
            )
            target_count = target_result.rowcount

            return source_count + target_count

    def grant_default_permissions(self, agent_name: str, owner_username: str) -> int:
        """
        Grant default permissions for a new agent.

        RESTRICTIVE DEFAULT (2026-02-19): New agents start with NO permissions.
        Owners must explicitly grant permissions via the Permissions tab.

        This is a no-op function that returns 0 permissions granted.
        The method is kept for API compatibility and potential future use.

        Previously (Option B): Granted bidirectional permissions with all
        same-owner agents automatically. Changed to restrictive default for
        better security - agents should explicitly opt-in to collaboration.

        Returns number of permissions created (always 0 with restrictive default).
        """
        # Restrictive default: no automatic permissions
        # Owners must explicitly configure permissions in the UI
        return 0
