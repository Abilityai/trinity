"""A script playbook run is marked on its execution row (#1512, checkpoint H9).

One nullable JSON TEXT column, ``schedule_executions.script_run``: NULL means a
model run (every row written before or outside the feature), a JSON object
means the row was a script playbook run and carries its record (playbook,
script, exit code, commit, ...). Both migration tracks, both DDL sources, and
the ``database.py`` facade delegation are pinned here.

Harness: the unit island's real per-process SQLite (``init_database()`` builds
the full schema). Agent names are unique to this file.
"""
from __future__ import annotations

import json
import os
import sys
import uuid

import pytest

pytest.importorskip("sqlalchemy")

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit

COLUMN = "script_run"
SQLITE_MIGRATION = "execution_script_run"
ALEMBIC_REVISION = "0130_execution_script_run"
ALEMBIC_PARENT = "0129_visitor_shell_default_off"
AGENT = "agent-1512-script-run"


@pytest.fixture
def real_db():
    from database import db as real
    return real


def _new_row(real_db) -> str:
    row = real_db.create_task_execution(
        agent_name=AGENT, message="/nightly-backup", triggered_by="manual")
    assert row is not None
    return row.id


class TestSchema:
    def test_the_column_is_selectable_on_the_migrated_db(self, real_db):
        from sqlalchemy import select
        from db.engine import get_engine
        from db.tables import schedule_executions
        with get_engine().connect() as conn:
            conn.execute(select(schedule_executions.c.script_run).limit(1)).all()

    def test_the_sqlite_migration_is_registered_once_last_and_is_idempotent(self):
        import sqlite3
        from db import migrations
        names = [name for name, _fn in migrations.MIGRATIONS]
        assert names.count(SQLITE_MIGRATION) == 1
        assert names.index(SQLITE_MIGRATION) > names.index("operator_queue_raise_history")
        fn = dict(migrations.MIGRATIONS)[SQLITE_MIGRATION]
        conn = sqlite3.connect(":memory:")
        cur = conn.cursor()
        cur.execute("CREATE TABLE schedule_executions (id TEXT PRIMARY KEY)")
        fn(cur, conn)
        fn(cur, conn)
        cols = [(r[1], r[2]) for r in cur.execute("PRAGMA table_info(schedule_executions)")]
        assert cols == [("id", "TEXT"), (COLUMN, "TEXT")]

    def test_the_alembic_revision_issues_the_same_ddl(self, monkeypatch):
        import importlib.util
        path = os.path.join(_BACKEND, "migrations", "versions", f"{ALEMBIC_REVISION}.py")
        spec = importlib.util.spec_from_file_location("rev_1512_script_run", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert (mod.revision, mod.down_revision) == (ALEMBIC_REVISION, ALEMBIC_PARENT)

        class _Op:
            def __init__(self):
                self.sent = []

            def execute(self, sql):
                self.sent.append(" ".join(str(sql).split()))

        up, down = _Op(), _Op()
        monkeypatch.setattr(mod, "op", up)
        mod.upgrade()
        assert up.sent == [f"ALTER TABLE schedule_executions ADD COLUMN IF NOT EXISTS {COLUMN} TEXT"]
        monkeypatch.setattr(mod, "op", down)
        mod.downgrade()
        assert down.sent == [f"ALTER TABLE schedule_executions DROP COLUMN IF EXISTS {COLUMN}"]

    def test_both_ddl_sources_carry_the_column(self):
        from db.schema import TABLES as SCHEMA
        from db.tables import schedule_executions
        assert f"{COLUMN} TEXT" in SCHEMA["schedule_executions"]
        assert COLUMN in schedule_executions.c

    def test_the_version_line_has_one_head_and_this_revision_is_on_it(self):
        """The same check the required `schema-parity` gate runs (#2068), and
        this revision is the head or an ancestor of it: a later revision
        stacked on top must not turn this red."""
        import subprocess
        repo = os.path.abspath(os.path.join(_BACKEND, "..", ".."))
        out = subprocess.run(
            [sys.executable, os.path.join(repo, "scripts", "ci", "check_alembic_heads.py"),
             os.path.join(_BACKEND, "migrations", "versions")],
            capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stdout + out.stderr
        from alembic.script import ScriptDirectory
        script = ScriptDirectory(os.path.join(_BACKEND, "migrations"))
        line = [rev.revision for rev in script.walk_revisions("base", "heads")]
        assert ALEMBIC_REVISION in line
        assert script.get_revision(ALEMBIC_REVISION).down_revision == ALEMBIC_PARENT


class TestRecord:
    def test_a_new_row_is_a_model_run(self, real_db):
        eid = _new_row(real_db)
        assert real_db.get_execution(eid).script_run is None
        assert real_db.get_execution_script_run(eid) is None

    def test_the_record_round_trips_through_the_facade(self, real_db):
        eid = _new_row(real_db)
        record = {"playbook": "nightly-backup", "script": "run.sh",
                  "commit": "abc123", "dirty": False}
        assert real_db.set_execution_script_run(eid, record) is True
        assert real_db.get_execution_script_run(eid) == record
        assert json.loads(real_db.get_execution(eid).script_run) == record

    def test_a_second_write_replaces_the_record(self, real_db):
        """The runner writes the start record, then the full record at the end."""
        eid = _new_row(real_db)
        real_db.set_execution_script_run(eid, {"playbook": "p", "script": "run.sh"})
        final = {"playbook": "p", "script": "run.sh", "exit_code": 0,
                 "result_format": "text", "truncated": False, "timed_out": False}
        real_db.set_execution_script_run(eid, final)
        assert real_db.get_execution_script_run(eid) == final

    def test_an_unclaimed_only_write_never_replaces_a_claimed_terminal(self, real_db):
        """Review H1: the runner's start record never overwrites a cancel's claim."""
        eid = _new_row(real_db)
        claimed = {"playbook": "p", "script": "run.sh", "terminal": "cancelled"}
        assert real_db.set_execution_script_run(eid, claimed, claim_terminal=True) is True
        assert real_db.set_execution_script_run(
            eid, {"playbook": "p", "script": "run.sh"}, unclaimed_only=True) is False
        assert real_db.get_execution_script_run(eid) == claimed
        fresh = _new_row(real_db)
        assert real_db.set_execution_script_run(
            fresh, {"playbook": "p", "script": "run.sh"}, unclaimed_only=True) is True

    def test_an_unknown_row_writes_nothing(self, real_db):
        missing = f"no-such-{uuid.uuid4().hex}"
        assert real_db.set_execution_script_run(missing, {"playbook": "p"}) is False
        assert real_db.get_execution_script_run(missing) is None

    @pytest.mark.parametrize("bad", [None, "run.sh", ["run.sh"], {}])
    def test_only_a_non_empty_object_is_a_record(self, real_db, bad):
        """NULL is the model-run mark; it is never written by this setter."""
        eid = _new_row(real_db)
        with pytest.raises(ValueError):
            real_db.set_execution_script_run(eid, bad)
        assert real_db.get_execution_script_run(eid) is None

    def test_an_unreadable_stored_value_reads_as_a_marked_run(self, real_db):
        """A corrupt record must not read as 'model run' (that is NULL only)."""
        from sqlalchemy import update
        from db.engine import get_engine
        from db.tables import schedule_executions
        eid = _new_row(real_db)
        with get_engine().begin() as conn:
            conn.execute(update(schedule_executions)
                         .where(schedule_executions.c.id == eid)
                         .values(script_run="{not json"))
        assert real_db.get_execution_script_run(eid) == {"unreadable": True}
