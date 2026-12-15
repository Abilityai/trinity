"""
Database test harness (#300, #4175).

Unit tests run on PostgreSQL only. ``db_backend`` points the engine at this
process's harness database (``TEST_POSTGRES_URL``, created per process by
``pg_test_target.setup_process_databases``) and gives each test a fresh
schema: the ``public`` schema is dropped and rebuilt from
``db.schema.init_schema_postgres``. Seeds go through the active SQLAlchemy
engine. Nothing here imports ``database`` / ``services`` / ``config``, so
lightweight tests keep a minimal import surface.

Usage
-----
    from db_harness import db_backend, seed_schedule, seed_execution

    def test_something(db_backend):
        seed_schedule("sid-1")
        seed_execution("sid-1", duration_ms=100)
        ...
"""

from __future__ import annotations

import os

import pytest
from pg_test_target import validate_postgres_test_url
from sqlalchemy import text

SQLITE = "sqlite"
POSTGRES = "postgres"


def available_backends() -> list[str]:
    """PostgreSQL only (#4175). Kept for callers that parametrize on it."""
    return [POSTGRES]


def _reset_postgres() -> None:
    """Drop + recreate the public schema for a clean per-test slate.

    The engine's own URL is checked here, at the point of destruction: a test
    can repoint DATABASE_URL after the session check ran.
    """
    from db.engine import get_engine

    engine = get_engine()
    validate_postgres_test_url(engine.url, "DATABASE_URL")
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))


def bootstrap_schema() -> None:
    """Build the full production schema on the active engine.

    ``init_schema_postgres`` emits the same head DDL the Alembic baseline
    reuses, including UNIQUE constraints and append-only triggers.
    Import-light: ``db.schema`` pulls in no ``services``/``config`` chain.
    """
    from db.engine import get_engine
    from db.schema import init_schema_postgres

    init_schema_postgres(get_engine())


# One schema build per process, cloned per test (the #4096 idea on
# PostgreSQL): `CREATE DATABASE ... TEMPLATE` copies the built schema in a
# fraction of the time `init_schema_postgres` takes.
_TEMPLATE_BUILT: str | None = None


def _template_name(url) -> str:
    return f"{url.database[:-len('_test')]}_tpl_test"


def _clone_from_template() -> None:
    global _TEMPLATE_BUILT
    from db.engine import dispose_engines
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url
    from sqlalchemy.pool import NullPool

    url = make_url(os.environ["TEST_POSTGRES_URL"])
    validate_postgres_test_url(url, "TEST_POSTGRES_URL")
    template = _template_name(url)
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        if _TEMPLATE_BUILT != template:
            dispose_engines()
            _reset_postgres()
            bootstrap_schema()
            _raise_sequences()
            dispose_engines()
            with admin.connect() as conn:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{template}" WITH (FORCE)'))
                conn.execute(text(f'CREATE DATABASE "{template}" TEMPLATE "{url.database}"'))
            import atexit
            from pg_test_target import _drop
            atexit.register(_drop, url.render_as_string(hide_password=False), template)
            _TEMPLATE_BUILT = template
            return
        dispose_engines()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{url.database}" TEMPLATE "{template}"'))
    finally:
        admin.dispose()


# Tests seed rows with explicit small ids (`users.id = 1`) and then let the
# code under test insert more. SQLite's rowid picks max+1; a PostgreSQL
# sequence does not see explicit ids, so its first value would collide.
SEQUENCE_START = 100000


def _raise_sequences() -> None:
    from db.engine import get_engine

    with get_engine().begin() as conn:
        for (seq,) in conn.execute(text(
                "SELECT quote_ident(sequence_schema) || '.' || quote_ident(sequence_name) "
                "FROM information_schema.sequences WHERE sequence_schema = 'public'")):
            conn.execute(text("SELECT setval(:s, :v, false)"), {"s": seq, "v": SEQUENCE_START})


def fresh_database(monkeypatch) -> None:
    """Point the engine at this process's harness database with a fresh schema.

    For a fixture that cannot take ``db_backend`` (module scope, a second world
    built mid-test): pass a ``pytest.MonkeyPatch``. Same result as
    ``db_backend``.
    """
    _activate_backend(POSTGRES, None, monkeypatch)


def _activate_backend(backend: str = POSTGRES, tmp_path=None, monkeypatch=None, tmp_path_factory=None) -> None:
    """Point the engine at this process's harness database (``TEST_POSTGRES_URL``,
    see ``pg_test_target.setup_process_databases``) with a fresh schema."""
    if backend != POSTGRES:  # pragma: no cover - guard
        raise ValueError(f"unknown backend {backend!r}")
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_POSTGRES_URL"])
    _clone_from_template()


@pytest.fixture(params=available_backends())
def db_backend(request, tmp_path, monkeypatch, tmp_path_factory):
    """The test database (PostgreSQL), with a fresh schema.

    Yields ``"postgres"``. Disposes cached engines on teardown so the next
    test starts clean.
    """
    from db.engine import dispose_engines

    _activate_backend(request.param, tmp_path, monkeypatch, tmp_path_factory)
    try:
        yield request.param
    finally:
        dispose_engines()


# ----------------------------------------------------------------------
# Engine-based seed helpers (write to the active backend, not raw sqlite3).
# Cover the common scheduling/ownership tables; tests needing other tables
# seed them the same way via ``get_engine()``.
# ----------------------------------------------------------------------

def _engine():
    from db.engine import get_engine

    return get_engine()


def run(sql: str, **binds):
    """Execute a write statement on the active engine (named :binds)."""
    with _engine().begin() as conn:
        conn.execute(text(sql), binds)


def scalar(sql: str, **binds):
    """Return the first column of the first row (or None) — named :binds."""
    with _engine().connect() as conn:
        return conn.execute(text(sql), binds).scalar()


def count(table: str, where: str = "1=1", **binds) -> int:
    """COUNT(*) helper that works on both backends (named :binds in `where`)."""
    return scalar(f"SELECT COUNT(*) FROM {table} WHERE {where}", **binds) or 0


def _translate_qmarks(sql: str, params):
    """Translate sqlite-style ?-placeholders + a param sequence to named binds.

    Passes dict params (already named) and empty params through untouched.
    """
    if params is None:
        params = ()
    if isinstance(params, dict):
        return sql, params
    binds = {f"p{i}": v for i, v in enumerate(params)}
    out = sql
    for i in range(len(params)):
        out = out.replace("?", f":p{i}", 1)
    return out, binds


class _Cursor:
    """sqlite3.Cursor-like view over engine results (materialised per execute)."""

    def __init__(self):
        self._rows = []
        self._i = 0

    def execute(self, sql: str, params=()):
        from sqlalchemy import text

        sql2, binds = _translate_qmarks(sql, params)
        with _engine().begin() as conn:  # autocommit on exit (writes persist)
            res = conn.execute(text(sql2), binds)
            self._rows = list(res.fetchall()) if res.returns_rows else []
        self._i = 0
        return self

    def fetchone(self):
        if self._i < len(self._rows):
            row = self._rows[self._i]
            self._i += 1
            return row
        return None

    def fetchall(self):
        rows = self._rows[self._i:]
        self._i = len(self._rows)
        return rows


class EngineConn:
    """sqlite3.Connection-like shim over the active engine (#300).

    Lets the "returned-conn" test fixtures (which yield a raw sqlite3
    connection for direct verification reads / legacy-row seeding) run on
    either backend. Accepts ?-style SQL + a param sequence, autocommits each
    statement, and returns SQLAlchemy ``Row`` objects (which support both
    positional ``row[0]`` and key ``row["col"]`` access — matching how the
    tests consume sqlite3 rows). ``.commit()``/``.close()`` are no-ops
    (writes already autocommit); usable as a context manager.
    """

    def execute(self, sql: str, params=()):
        return _Cursor().execute(sql, params)

    def cursor(self):
        return _Cursor()

    def commit(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def engine_conn() -> EngineConn:
    """Return a sqlite3.Connection-like shim bound to the active engine."""
    return EngineConn()


def seed_user(user_id: int = 1, username: str = "owner", role: str = "user") -> int:
    """Insert a users row (idempotent on username). Returns the id."""
    with _engine().begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, username, role, created_at, updated_at) "
                "VALUES (:id, :u, :r, :n, :n)"
            ),
            {"id": user_id, "u": username, "r": role, "n": "2026-01-01T00:00:00Z"},
        )
    return user_id


def seed_agent(agent_name: str = "agent-1", owner_id: int = 1) -> None:
    """Insert an agent_ownership row."""
    with _engine().begin() as conn:
        conn.execute(
            text(
                "INSERT INTO agent_ownership (agent_name, owner_id, created_at) "
                "VALUES (:a, :o, :n)"
            ),
            {"a": agent_name, "o": owner_id, "n": "2026-01-01T00:00:00Z"},
        )


def seed_schedule(
    sid: str,
    agent_name: str = "agent-1",
    owner_id: int = 1,
    deleted_at: str | None = None,
) -> None:
    """Insert an agent_schedules row via the active engine."""
    with _engine().begin() as conn:
        conn.execute(
            text(
                "INSERT INTO agent_schedules "
                "(id, agent_name, name, cron_expression, message, enabled, "
                " timezone, owner_id, created_at, updated_at, deleted_at) "
                "VALUES (:id, :a, 'sched', '0 0 * * *', 'hi', 1, 'UTC', "
                " :o, :n, :n, :del)"
            ),
            {"id": sid, "a": agent_name, "o": owner_id,
             "n": "2026-01-01T00:00:00Z", "del": deleted_at},
        )


def seed_execution(
    sid: str,
    agent_name: str = "agent-1",
    *,
    exec_id: str | None = None,
    started_at: str = "2026-01-01T00:00:00.000000Z",
    status: str = "success",
    duration_ms: int | None = 1000,
    cost: float | None = 0.01,
    tool_calls=None,
    triggered_by: str = "schedule",
) -> str:
    """Insert a schedule_executions row via the active engine. Returns its id."""
    import json

    if exec_id is None:
        exec_id = f"e-{sid}-{started_at[-10:]}-{status}-{duration_ms}"
    if isinstance(tool_calls, list):
        tool_calls = json.dumps(tool_calls)
    with _engine().begin() as conn:
        conn.execute(
            text(
                "INSERT INTO schedule_executions "
                "(id, schedule_id, agent_name, status, started_at, duration_ms, "
                " cost, tool_calls, triggered_by, message) "
                "VALUES (:id, :sid, :a, :st, :sa, :du, :co, :tc, :tb, '')"
            ),
            {"id": exec_id, "sid": sid, "a": agent_name, "st": status,
             "sa": started_at, "du": duration_ms, "co": cost,
             "tc": tool_calls, "tb": triggered_by},
        )
    return exec_id
