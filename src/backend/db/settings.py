"""
System settings database operations.

Stores system-wide configuration like the Trinity prompt that applies to all agents.

Converted from raw sqlite3 to SQLAlchemy Core (#300) so it runs unchanged on
both SQLite and PostgreSQL. Queries are built from the ``system_settings`` table
in ``db/tables.py``; the engine is resolved via ``db/engine.py``.
"""

import hashlib
from datetime import datetime
from typing import Callable, Dict, List, Optional, Any, Sequence

from sqlalchemy import select, delete

from .engine import get_engine, make_insert
from .tables import system_settings
from db_models import SystemSetting
from utils import request_memo
from utils.helpers import utc_now_iso


class SettingsOperations:
    """System settings database operations."""

    @staticmethod
    def _row_to_setting(row) -> SystemSetting:
        """Convert a database row to SystemSetting model."""
        return SystemSetting(
            key=row["key"],
            value=row["value"],
            updated_at=datetime.fromisoformat(row["updated_at"])
        )

    # =========================================================================
    # Settings CRUD Operations
    # =========================================================================

    def get_setting(self, key: str) -> Optional[SystemSetting]:
        """
        Get a system setting by key.

        Returns None if the setting doesn't exist.
        """
        stmt = select(
            system_settings.c.key,
            system_settings.c.value,
            system_settings.c.updated_at,
        ).where(system_settings.c.key == key)
        with get_engine().connect() as conn:
            row = conn.execute(stmt).mappings().first()
            if row:
                return self._row_to_setting(row)
            return None

    @request_memo.memoized_method
    def get_setting_value(self, key: str, default: str = None) -> Optional[str]:
        """
        Get just the value of a setting.

        Returns the default if the setting doesn't exist.
        """
        setting = self.get_setting(key)
        if setting:
            return setting.value
        return default

    def set_setting(self, key: str, value: str) -> SystemSetting:
        """
        Set a system setting value (upsert).

        Creates the setting if it doesn't exist, updates if it does.
        Returns the updated setting.

        Refuses a cleartext write to a credential-bearing key (ent#435) — see
        ``services.secret_settings.assert_plaintext_write_allowed``. The guard
        lives at the SINK rather than only on the routes because the generic
        ``PUT /api/settings/{key}`` catch-all can write ANY key, which is how the
        same door was found open by #506, #1609, ent#12, #1644, ent#14 and
        ent#346 in turn; validate at the boundary AND at the sink (#1525). It
        raises ``SecretSettingWriteError`` (a ``ValueError``), not an
        ``HTTPException`` — this layer holds no HTTP concerns (Invariant #1).

        Imported lazily, matching every other ``db/`` → ``services/`` credential
        edge (``db/users.py``, ``db/slack_channels.py``, ``db/agent_settings/git_pat.py``).
        """
        from services.secret_settings import assert_plaintext_write_allowed

        assert_plaintext_write_allowed(key)

        # #2380: install provenance is write-once and is never UPDATED. This
        # method is an upsert, so it is the wrong instrument for that key by
        # construction — the recorder uses `insert_setting_if_absent` below.
        # Guarded here as well as on both catch-all routes for the reason this
        # docstring already gives: a boundary-only guard protects the doors that
        # exist today, and the six issues listed above are all the same door
        # being found open somewhere new.
        from config import INSTALL_SOURCE_SETTING_KEY

        if key == INSTALL_SOURCE_SETTING_KEY:
            raise ValueError(
                f"{INSTALL_SOURCE_SETTING_KEY} is write-once install provenance "
                "and cannot be set through set_setting(); it is recorded at boot "
                "from TRINITY_INSTALL_SOURCE via insert_setting_if_absent()"
            )

        now = utc_now_iso()

        stmt = (
            make_insert(system_settings)
            .values(key=key, value=value, updated_at=now)
            .on_conflict_do_update(
                index_elements=[system_settings.c.key],
                set_={"value": value, "updated_at": now},
            )
        )
        with get_engine().begin() as conn:
            conn.execute(stmt)

        return SystemSetting(
            key=key,
            value=value,
            updated_at=datetime.fromisoformat(now)
        )

    def insert_setting_if_absent(self, key: str, value: str) -> bool:
        """Insert a setting only when the key does not already exist (#2380).

        Returns True when a row was actually written.

        The write-once counterpart to ``set_setting``. It cannot overwrite, so
        unlike the upsert it is safe to expose without a per-key policy check:
        the worst a caller can do is fail to change anything. That property is
        what lets ``set_setting`` refuse ``install_source`` outright.

        Uses ``on_conflict_do_nothing`` so write-once is enforced by the PRIMARY
        KEY rather than by a preceding SELECT. The read-then-write shape it
        replaces is a check-then-act, and while the PostgreSQL boot path is
        serialised by the advisory lock in ``alembic_runner.upgrade_to_head``,
        resting a security property on an unrelated lock's scheduling is how it
        quietly stops holding when that lock moves. Mirrors the SQLite arm's
        ``INSERT OR IGNORE`` (``_seed_fresh_install_retention`` uses the same
        pair), so both backends enforce it the same way.
        """
        now = utc_now_iso()
        stmt = (
            make_insert(system_settings)
            .values(key=key, value=value, updated_at=now)
            .on_conflict_do_nothing(index_elements=["key"])
        )
        with get_engine().begin() as conn:
            result = conn.execute(stmt)
        return bool(result.rowcount)

    def update_settings_together(
        self,
        keys: Sequence[str],
        decide: Callable[[Dict[str, Optional[str]]], Optional[Dict[str, Optional[str]]]],
    ) -> Dict[str, Optional[str]]:
        """Read `keys`, let `decide` say what to write, and write it: ONE
        serialized step (trinity-enterprise#1421).

        `decide` gets `{key: value or None}` for every key and returns the
        writes to make, `{key: value}` to upsert or `{key: None}` to delete
        (empty or None: nothing). It runs while the lock is held, so the state
        it decides on is the state its writes land on: no other caller of this
        method on the same keys can read or write in between, in this process
        or any other worker. PostgreSQL: `pg_advisory_xact_lock` on a key
        derived from the key set; SQLite: `BEGIN IMMEDIATE` (the
        db/operator_queue.py precedent). Fails closed: a lock that cannot be
        taken raises, and nothing is written. Returns the writes made.

        Only callers that pass the same key set serialize with each other; a
        plain `set_setting` on one of these keys does not take the lock, so a
        pair written this way must be written ONLY this way.
        """
        from services.secret_settings import assert_plaintext_write_allowed

        keys = tuple(sorted(set(keys)))
        with get_engine().begin() as conn:
            self._lock_settings(conn, keys)
            rows = conn.execute(
                select(system_settings.c.key, system_settings.c.value)
                .where(system_settings.c.key.in_(keys))
            ).all()
            current: Dict[str, Optional[str]] = {k: None for k in keys}
            current.update({k: v for k, v in rows})
            writes = decide(dict(current)) or {}
            now = utc_now_iso()
            for key, value in writes.items():
                if key not in keys:
                    raise ValueError(f"{key} is not one of the settings this step holds")
                if value is None:
                    conn.execute(delete(system_settings).where(system_settings.c.key == key))
                    continue
                assert_plaintext_write_allowed(key)
                conn.execute(
                    make_insert(system_settings)
                    .values(key=key, value=value, updated_at=now)
                    .on_conflict_do_update(
                        index_elements=[system_settings.c.key],
                        set_={"value": value, "updated_at": now},
                    )
                )
        return dict(writes)

    @staticmethod
    def _lock_settings(conn, keys: Sequence[str]) -> None:
        """Serialize `update_settings_together` on one key set until COMMIT/ROLLBACK."""
        dialect = conn.engine.dialect.name
        if dialect == "postgresql":
            key = int.from_bytes(
                hashlib.sha256(("settings:" + "\x00".join(keys)).encode("utf-8")).digest()[:8],
                "big", signed=True,
            )
            conn.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (key,))
        elif dialect == "sqlite":
            # pysqlite has not sent BEGIN yet (it defers until DML), so this opens
            # the transaction with the RESERVED lock already held.
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        else:  # pragma: no cover - no third backend ships
            raise RuntimeError(f"no settings lock for {dialect}")

    def delete_setting(self, key: str) -> bool:
        """
        Delete a system setting.

        Returns True if the setting was deleted.
        """
        stmt = delete(system_settings).where(system_settings.c.key == key)
        with get_engine().begin() as conn:
            result = conn.execute(stmt)
            return result.rowcount > 0

    def get_all_settings(self) -> List[SystemSetting]:
        """
        Get all system settings.

        Returns a list of all settings.
        """
        stmt = select(
            system_settings.c.key,
            system_settings.c.value,
            system_settings.c.updated_at,
        ).order_by(system_settings.c.key)
        with get_engine().connect() as conn:
            rows = conn.execute(stmt).mappings().all()
            return [self._row_to_setting(row) for row in rows]

    def get_settings_dict(self) -> Dict[str, str]:
        """
        Get all settings as a simple key-value dictionary.

        Useful for quick access to multiple settings.
        """
        settings = self.get_all_settings()
        return {s.key: s.value for s in settings}
