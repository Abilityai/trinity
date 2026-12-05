"""
PostgreSQL schema bootstrap test (#300, experimental backend).

Proves `db/schema.py:init_schema_postgres` builds the entire Trinity schema on
a real PostgreSQL engine from the same `TABLES`/`INDEXES` strings used for
SQLite, and that the audit_log append-only triggers are translated to PL/pgSQL
and actually fire.

Runs only when `TEST_POSTGRES_URL` names a test database (its name must mark it
for tests, see `tests/pg_test_target.py`); unset, the whole module is skipped, so
CI without a postgres service stays green.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

sqlalchemy = pytest.importorskip("sqlalchemy")
from sqlalchemy import create_engine, text  # noqa: E402

_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
from pg_test_target import require_postgres_test_url  # noqa: E402

# abilityai/trinity-enterprise#1130: no default URL. Unset, the module skips
# without connecting; a database whose name is not marked for tests refuses
# the run; a marked one that cannot be reached fails the module.
PG_URL = require_postgres_test_url()


def _load_schema():
    spec = importlib.util.spec_from_file_location("_schema_pg_test", _BACKEND / "db/schema.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def pg_engine():
    """A clean public schema on the test PostgreSQL, torn down after."""
    admin = create_engine(PG_URL)
    with admin.begin() as c:
        c.execute(text("DROP SCHEMA public CASCADE"))
        c.execute(text("CREATE SCHEMA public"))
    admin.dispose()
    eng = create_engine(PG_URL)
    yield eng
    eng.dispose()


def test_all_tables_created(pg_engine):
    schema = _load_schema()
    schema.init_schema_postgres(pg_engine)
    schema.init_schema_postgres(pg_engine)  # idempotent

    with pg_engine.connect() as c:
        tables = {
            r[0]
            for r in c.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema='public'"
                )
            )
        }
    missing = set(schema.TABLES.keys()) - tables
    assert not missing, f"tables missing on PostgreSQL: {sorted(missing)}"


def test_serial_primary_key(pg_engine):
    """INTEGER PRIMARY KEY AUTOINCREMENT → SERIAL (auto-incrementing identity)."""
    schema = _load_schema()
    schema.init_schema_postgres(pg_engine)
    with pg_engine.connect() as c:
        default = c.execute(
            text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_name='users' AND column_name='id'"
            )
        ).scalar()
    assert default and "nextval" in default  # SERIAL


def test_audit_log_append_only_triggers_fire(pg_engine):
    schema = _load_schema()
    schema.init_schema_postgres(pg_engine)

    iso_now = "to_char((now() at time zone 'utc'),'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')"
    with pg_engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO audit_log (event_id,event_type,event_action,actor_type,timestamp,source) "
                f"VALUES ('e1','t','a','user',{iso_now},'api')"
            )
        )

    with pytest.raises(Exception) as ui:
        with pg_engine.begin() as c:
            c.execute(text("UPDATE audit_log SET actor_type='x' WHERE event_id='e1'"))
    assert "cannot be modified" in str(ui.value)

    with pytest.raises(Exception) as di:
        with pg_engine.begin() as c:
            c.execute(text("DELETE FROM audit_log WHERE event_id='e1'"))
    assert "retention period" in str(di.value)
