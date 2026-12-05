"""The systems a deploy or apply wrote (``system_registry``).

A system's membership is its tag, and a stored system tag looks like any other
tag; this table is what says a tag IS a system. One row per system name, written
by deploy and apply, read by ``GET /api/systems``. The first record wins: a
later deploy or apply of the same name leaves it as it is. No HTTP concerns, no
business rules. SQLAlchemy Core over ``db/tables.py`` so it runs unchanged on
SQLite and PostgreSQL.
"""
from __future__ import annotations

from typing import Dict, Iterable, Optional, Set

from sqlalchemy import select

from .engine import get_engine, make_insert
from .tables import system_registry


class SystemRegistryOperations:
    """Composed into ``DatabaseManager``."""

    def record_system(self, name: str, *, naming: str, recorded_by: Optional[str],
                      recorded_at: str) -> bool:
        """Record that ``name`` is a system. True when this call wrote the row,
        False when it was already recorded (the first record is kept)."""
        stmt = make_insert(system_registry).values(
            name=name, naming=naming, recorded_by=recorded_by, recorded_at=recorded_at,
        ).on_conflict_do_nothing(index_elements=["name"])
        with get_engine().begin() as conn:
            return bool(conn.execute(stmt).rowcount)

    def get_recorded_systems(self, names: Iterable[str]) -> Set[str]:
        """The subset of ``names`` that are recorded systems."""
        wanted = sorted({n for n in names if n})
        if not wanted:
            return set()
        found: Set[str] = set()
        with get_engine().connect() as conn:
            for i in range(0, len(wanted), 500):
                chunk = wanted[i:i + 500]
                stmt = select(system_registry.c.name).where(system_registry.c.name.in_(chunk))
                found.update(r[0] for r in conn.execute(stmt))
        return found

    def get_system_record(self, name: str) -> Optional[Dict]:
        stmt = select(system_registry).where(system_registry.c.name == name)
        with get_engine().connect() as conn:
            row = conn.execute(stmt).mappings().first()
            return dict(row) if row else None

    def delete_system_record(self, name: str) -> bool:
        """Forget a system (a teardown that removed every member)."""
        with get_engine().begin() as conn:
            return bool(conn.execute(
                system_registry.delete().where(system_registry.c.name == name)).rowcount)
