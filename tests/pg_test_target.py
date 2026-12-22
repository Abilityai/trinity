"""Which PostgreSQL database a test run may touch (abilityai/trinity-enterprise#1130).

The PostgreSQL test suites drop schemas, truncate tables and rewrite migration
state on the database they are given. They used to fall back to
``postgresql://trinity:trinity@localhost:5432/trinity`` when no URL was set,
and took "it answered ``SELECT 1``" as permission to do all of that. A
developer's own PostgreSQL, a tunnel or a merge host answering on 5432 lost
its rows.

The rule now: a test touches a PostgreSQL database only when a variable names
it explicitly AND the database's name says it is for tests. A name qualifies
when its LAST word is ``test``, ``tests``, ``pytest`` or ``ci``, words being
separated by ``_`` or ``-``, compared case-insensitively in ASCII only:
``trinity_test``, ``trinity_ci``, ``x-ci`` and ``TRINITY-CI`` pass;
``trinity``, ``postgres``, ``testdb``, ``customer_contest``, ``prod_ci_backup``,
``test_production`` and ``trinity_c\u0131`` (a dotless i) do not. The marker
must close the name so that a name merely mentioning CI or tests somewhere in
the middle (``ci-prod``, ``tests_prod``) is not taken for a test database.

Entry points:

* ``check_session_environment()`` -- each conftest calls it at import, before
  anything can reach a database. It refuses the run when
  ``TEST_POSTGRES_URL``, ``TRINITY_TEST_PG_URL`` or a PostgreSQL
  ``DATABASE_URL`` names a database that is not marked for tests.
* ``postgres_test_url(var)`` -- the validated URL, or ``None`` when the
  variable is unset.
* ``require_postgres_test_url(var)`` -- for a module whose every test needs
  PostgreSQL: skips the module when the variable is unset, fails it when the
  named database cannot be reached (the caller declared a target, so a down
  server must not read as green).
* ``validate_postgres_test_url(url, source)`` -- the same check on a URL that
  is already built, for the last line before a destructive statement.

No message here ever contains the URL. A password can sit in the URL's
userinfo and in its query string (``password=``, ``sslpassword=``), and
hiding only the userinfo still prints the query. Messages name the variable
and the database, nothing else.

This file must stay self-contained (stdlib, ``sqlalchemy.engine.make_url`` and
pytest): the conftests load it by file path before the backend is importable.
The public test tree (``tests/pg_test_target.py``) and the enterprise one
(``tests/_pg_test_target.py``) each carry a byte-identical copy, because
neither tree can import the other; the enterprise tests check the two match.
"""

from __future__ import annotations

import atexit
import os
import re
from collections.abc import Mapping

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.pool import NullPool

#: The variables the test trees use to name a PostgreSQL database for tests.
TEST_URL_VARIABLES = ("TEST_POSTGRES_URL", "TRINITY_TEST_PG_URL")

#: ``test``/``tests``/``pytest``/``ci`` as the last ``_``/``-``-separated word.
#: ``re.ASCII``: without it IGNORECASE folds non-ASCII letters (``\u0131``) to ``i``.
#: ``\Z``, not ``$``: ``$`` also matches before a trailing newline.
_TEST_NAME_WORD = re.compile(
    r"(?:^|[_-])(?:test|tests|pytest|ci)\Z", re.IGNORECASE | re.ASCII
)

#: Query parameters a PostgreSQL driver reads to pick its database or a whole
#: connection profile. With one of them, the database the driver connects to
#: is not the one the URL's path names (``.../trinity_test?dbname=trinity``
#: connects to ``trinity``), so the name check would be checking the wrong thing.
_TARGET_QUERY_KEYS = frozenset({"dbname", "database", "service"})

#: Bounds every reachability probe, so a black-holed host cannot stall collection.
PROBE_CONNECT_TIMEOUT_SECONDS = 5

_RULE = (
    "Tests that use PostgreSQL drop and rewrite tables, so a test run only "
    "touches a database whose name ends in the word test, tests, pytest or ci, "
    "separated from the rest by _ or - (for example trinity_test)."
)


class UnsafePostgresTestTarget(pytest.UsageError):
    """A PostgreSQL target a test run must not touch.

    The message names the variable and the database, never the URL.
    """


def is_test_database_name(name: str | None) -> bool:
    """True when ``name`` marks a database as one meant for tests."""
    return bool(name) and _TEST_NAME_WORD.search(name) is not None


def _refusal(source: str, problem: str) -> UnsafePostgresTestTarget:
    return UnsafePostgresTestTarget(
        f"{source} {problem}. {_RULE} Unset {source} or point it at such a database."
    )


def _parse(value: str, source: str) -> URL:
    if not value.strip():
        raise _refusal(source, "is blank")
    try:
        return make_url(value)
    except Exception:
        # The parser's own message quotes the whole string, password included.
        raise _refusal(source, "is not a database URL that can be parsed") from None


def validate_postgres_test_url(value: str | URL, source: str) -> None:
    """Raise ``UnsafePostgresTestTarget`` unless ``value`` names a PostgreSQL test database."""
    url = _parse(value, source) if isinstance(value, str) else value
    if url.get_backend_name() != "postgresql":
        raise _refusal(source, "is not a PostgreSQL URL")
    overrides = sorted(key for key in url.query if key.lower() in _TARGET_QUERY_KEYS)
    if overrides:
        raise _refusal(
            source,
            f"sets {', '.join(overrides)} in its query string, which can make the "
            "driver connect to a database other than the one its path names",
        )
    if not url.database:
        raise _refusal(source, "names no database")
    if not is_test_database_name(url.database):
        raise _refusal(
            source,
            f"names the database {url.database!r}, which is not marked as a test database",
        )


def postgres_test_url(
    var: str = "TEST_POSTGRES_URL", environ: Mapping[str, str] | None = None
) -> str | None:
    """The validated URL in ``var``, or ``None`` when it is unset or empty.

    Any other value must name a PostgreSQL test database; a blank, malformed,
    non-PostgreSQL or unmarked one raises ``UnsafePostgresTestTarget``.
    """
    env = os.environ if environ is None else environ
    value = env.get(var)
    if value is None or value == "":
        return None
    validate_postgres_test_url(value, var)
    return value


def check_session_environment(environ: Mapping[str, str] | None = None) -> None:
    """Refuse a test run whose environment names a PostgreSQL database not meant for tests.

    Called by each conftest at import, before the backend is imported (the
    unit conftest's ``import database`` runs migrations on whatever
    ``DATABASE_URL`` names). Checks every variable the test trees read a
    PostgreSQL target from, and ``DATABASE_URL`` when it is a PostgreSQL URL:
    the backend's engine prefers it to the per-test SQLite path, so an
    exported production URL would otherwise receive the tests' writes.
    A SQLite or unparsable ``DATABASE_URL`` is left alone.
    """
    env = os.environ if environ is None else environ
    for var in TEST_URL_VARIABLES:
        postgres_test_url(var, env)
    database_url = (env.get("DATABASE_URL") or "").strip()
    if not database_url:
        return
    try:
        backend = make_url(database_url).get_backend_name()
    except Exception:
        return
    if backend == "postgresql":
        validate_postgres_test_url(database_url, "DATABASE_URL")


def skip_reason(var: str = "TEST_POSTGRES_URL") -> str:
    """The skip reason for a PostgreSQL test when ``var`` is unset."""
    return (
        f"{var} is not set (set it to a PostgreSQL database whose name marks it "
        "for tests, for example .../trinity_test, to run)"
    )


def probe_postgres(url: str, source: str) -> None:
    """Fail (not skip) when the declared test database cannot be reached.

    The caller named this database, so a server that is down must read as
    red, not as a quiet skip. The probe is bounded by a connect timeout.
    """
    import sqlalchemy

    failure: str | None = None
    try:
        engine = sqlalchemy.create_engine(
            url, connect_args={"connect_timeout": PROBE_CONNECT_TIMEOUT_SECONDS}
        )
        try:
            with engine.connect() as conn:
                conn.execute(sqlalchemy.text("SELECT 1"))
        finally:
            engine.dispose()
    except Exception as exc:
        # Only the type: the driver's message carries the host and can carry the URL.
        failure = type(exc).__name__
    if failure is not None:
        pytest.fail(
            f"{source} names the test database {make_url(url).database!r}, but it "
            f"could not be reached ({failure}). Start that PostgreSQL server, or "
            f"unset {source} to skip these tests.",
            pytrace=False,
        )


def require_postgres_test_url(var: str = "TEST_POSTGRES_URL") -> str:
    """For a module whose every test needs PostgreSQL; call it at module import.

    Unset -> the module is skipped without opening a connection. Named but
    not a test database -> ``UnsafePostgresTestTarget``. Named and
    unreachable -> the module fails.
    """
    url = postgres_test_url(var)
    if url is None:
        pytest.skip(skip_reason(var), allow_module_level=True)
    probe_postgres(url, var)
    return url


# --- Per-process databases for the unit tier (#4175) -------------------------
#
# The unit tier runs on PostgreSQL only. ``TEST_POSTGRES_URL`` names a server
# and a database marked for tests (``pg_test_target``); each test process
# (the xdist controller and every worker) gets two databases of its own on
# that server, created at conftest load and dropped at exit:
#
# * ``<db>_<pid>_boot_test`` -> ``DATABASE_URL``. The ``import database``
#   preload runs ``init_database()`` (Alembic to head, seeds, admin) here.
# * ``<db>_<pid>_test`` -> ``TEST_POSTGRES_URL``. ``db_harness.db_backend``
#   and every test that reads ``TEST_POSTGRES_URL`` drop and rebuild its
#   ``public`` schema, so it must never be the boot database, and no two
#   processes may share it.
#
# The URL the run started with is kept in ``TRINITY_TEST_PG_BASE_URL``, so a
# worker that inherits the controller's environment derives its own pair.

BASE_VAR = "TRINITY_TEST_PG_BASE_URL"

MISSING = (
    "TEST_POSTGRES_URL is not set. The unit tier runs on PostgreSQL only (#4175). "
    "Start one and point the variable at it, for example:\n"
    "  docker run -d --name trinity-test-pg -e POSTGRES_USER=trinity -e POSTGRES_PASSWORD=t "
    "-e POSTGRES_DB=trinity_test -p 55432:5432 postgres:16-alpine\n"
    "  export TEST_POSTGRES_URL=postgresql://trinity:t@localhost:55432/trinity_test"
)


def base_url() -> str | None:
    """The server URL this run was started with, or None when none was given."""
    value = (os.environ.get(BASE_VAR) or os.environ.get("TEST_POSTGRES_URL") or "").strip()
    return value or None


def _admin(base: str):
    return create_engine(make_url(base), isolation_level="AUTOCOMMIT", poolclass=NullPool)


def _drop(base: str, name: str) -> None:
    engine = _admin(base)
    try:
        with engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    except Exception:  # exit-time cleanup must never mask the run's result
        pass
    finally:
        engine.dispose()


def create_database(base: str, name: str) -> str:
    """Create (or recreate) ``name`` beside ``base``'s database; drop it at exit."""
    engine = _admin(base)
    try:
        with engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        engine.dispose()
    atexit.register(_drop, base, name)
    url = make_url(base).set(database=name).render_as_string(hide_password=False)
    validate_postgres_test_url(url, "per-process test database")
    return url


def setup_process_databases() -> None:
    """Give this process its own boot and harness databases (see module doc)."""
    base = base_url()
    if base is None:
        raise RuntimeError(MISSING)
    validate_postgres_test_url(base, "TEST_POSTGRES_URL")
    probe_postgres(base, "TEST_POSTGRES_URL")
    os.environ[BASE_VAR] = base
    stem = f"{make_url(base).database}_{os.getpid()}"
    os.environ["DATABASE_URL"] = create_database(base, f"{stem}_boot_test")
    os.environ["TEST_POSTGRES_URL"] = create_database(base, f"{stem}_test")
