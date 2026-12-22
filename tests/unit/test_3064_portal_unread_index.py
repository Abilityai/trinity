"""#3064 — the Workspace unread count must not full-scan the message table.

`count_unread_by_session` runs on every 20 s Workspace poll, per open tab. Its
message arm filters `enterprise_portal_messages` by the viewer's `client_email`,
`role = 'assistant'`, the thread and `created_at` after a read cursor — and no
index served that predicate, so SQLite's plan was `SCAN m`: the cost of every
poll grew with the whole install's Workspace message volume.

The plan is read off the REAL query: the SQL `count_unread_by_session` actually
sends is captured at the cursor and EXPLAINed on the PostgreSQL test harness.
Pinning the SQL text by hand would let the test and the query drift apart.
Sequential and bitmap scans are switched off for the EXPLAIN so the plan on
near-empty test tables names an index whenever one serves the predicate; with
no usable index PostgreSQL still answers with a Seq Scan.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from db_harness import db_backend  # noqa: F401

pytestmark = pytest.mark.unit

_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

INDEX = "idx_portal_messages_unread"


def _captured_unread_sql():
    """Run the real `count_unread_by_session` and return the SQL + params it sent."""
    from sqlalchemy import event
    from db.engine import get_engine
    from client_portal import db as pdb
    engine = get_engine()
    seen = []

    def grab(conn, cursor, statement, parameters, context, executemany):
        if "enterprise_portal_messages" in statement:
            seen.append((statement, parameters))
    event.listen(engine, "before_cursor_execute", grab)
    try:
        pdb.count_unread_by_session("alice@example.com")
    finally:
        event.remove(engine, "before_cursor_execute", grab)
    assert seen, "count_unread_by_session sent no query touching the message table"
    return seen[0]


def _plan(sql, params):
    from db.engine import get_engine
    with get_engine().connect() as conn:
        cur = conn.connection.cursor()
        cur.execute("SET enable_seqscan = off")
        cur.execute("SET enable_bitmapscan = off")
        cur.execute(f"EXPLAIN {sql}", params)
        plan = [row[0] for row in cur.fetchall()]
        conn.rollback()
    return plan


def _message_steps(plan):
    return [p for p in plan if " on enterprise_portal_messages" in p]


def _scans_messages(plan):
    """A full scan of the messages table, as opposed to an index scan."""
    return [p for p in _message_steps(plan) if "Seq Scan" in p]


def _uses_index(plan):
    return [p for p in _message_steps(plan) if INDEX in p]


def test_the_unread_message_arm_uses_the_index_not_a_scan(db_backend):
    sql, params = _captured_unread_sql()
    plan = _plan(sql, params)
    assert _message_steps(plan), plan
    assert not _scans_messages(plan), f"message table full-scanned: {plan}"
    assert _uses_index(plan), f"{INDEX} not used: {plan}"


def test_without_the_index_the_same_query_scans(db_backend):
    """Negative control: the index assertion above can fail. Drop only the new
    index and the message arm stops using it."""
    from db_harness import run
    run(f"DROP INDEX IF EXISTS {INDEX}")
    sql, params = _captured_unread_sql()
    plan = _plan(sql, params)
    assert _message_steps(plan) and not _uses_index(plan), plan


def test_the_alembic_revision_creates_the_same_index_on_the_current_head():
    import re
    versions = _BACKEND / "migrations" / "versions"
    hits = [p for p in versions.glob("*.py") if INDEX in p.read_text()]
    assert len(hits) == 1, f"expected one Alembic revision carrying {INDEX}, found {hits}"
    src = hits[0].read_text()
    assert re.search(r"CREATE INDEX IF NOT EXISTS " + INDEX + r"\s*\"\s*\n?\s*\"ON enterprise_portal_messages\(client_email, role, session_id, created_at\)", src)
    assert "DROP INDEX IF EXISTS " + INDEX in src
