"""#4096: ``db_backend`` clones a per-process schema template instead of
rebuilding the schema for every test.

``init_schema_postgres`` is pure DDL, so a database built once per worker
process and cloned per test (``CREATE DATABASE ... TEMPLATE``) is
schema-identical. These tests pin both halves: the fixture no longer pays for
a build once the template exists, and each test writes to its own clone.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import db_harness  # noqa: E402
from db_harness import db_backend  # noqa: E402,F401  (fixture)


def _template_users() -> int:
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.pool import NullPool

    url = make_url(os.environ["TEST_POSTGRES_URL"])
    engine = create_engine(url.set(database=db_harness._template_name(url)), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return conn.execute(text("SELECT COUNT(*) FROM users")).scalar()
    finally:
        engine.dispose()


def test_activate_backend_does_not_rebuild_once_the_template_exists(monkeypatch):
    from db.engine import dispose_engines

    db_harness.fresh_database(monkeypatch)  # prime

    def _boom() -> None:  # pragma: no cover - the assertion is that this is never reached
        raise AssertionError("bootstrap_schema() ran for a test DB — the template was not used")

    monkeypatch.setattr(db_harness, "bootstrap_schema", _boom)
    try:
        db_harness.fresh_database(monkeypatch)
        assert db_harness.count("users") == 0
    finally:
        dispose_engines()


def test_each_test_gets_its_own_writable_copy(db_backend):
    """A row written through the active engine lands in the per-test clone,
    never in the shared template."""
    db_harness.seed_user(user_id=4096, username="u4096")
    assert db_harness.count("users", "id = :i", i=4096) == 1
    assert _template_users() == 0
