"""Whose turn an agent ended its own ask in (abilityai/trinity-enterprise#1632).

An agent withdraws or replaces its ask in somebody's turn. The row said only
"by the agent", and the audit row named the key's owner, who may have had
nothing to do with it. Pinned here: `turn_author` names the person or the
schedule of the turn the request names, only while that turn is running on the
agent, and says nothing when it does not know; the ending carries it; a person
reads it in words and no agent and no Workspace client reads it at all.
"""
from __future__ import annotations

import json
import os
import re
import sys
import uuid
from pathlib import Path

import pytest

pytest.importorskip("sqlalchemy")

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
for _path in (str(Path(__file__).resolve().parent), str(_BACKEND)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

pytestmark = pytest.mark.unit

from test_ent1225_continuation_tier import (  # noqa: E402,F401 — fixtures + harness
    A, B, MATE, MATE_EMAIL, OWNER, OWNER_EMAIL, STRANGER, _end, _key, _row, db_backend, world,
)

from database import db  # noqa: E402
from models import User  # noqa: E402
from services import turn_tier_service as T  # noqa: E402


def _schedule(world, agent=A):
    from db_models import ScheduleCreate
    return db.create_schedule(agent, OWNER, ScheduleCreate(
        name="Nightly close", cron_expression="0 3 * * *", message="close the books"))


def _scheduled(schedule_id, trigger="schedule", **fields):
    from db.write_params import TaskExecutionFields
    return db.create_task_execution(
        agent_name=A, message="m", triggered_by=trigger, schedule_id=schedule_id,
        fields=TaskExecutionFields(**fields)).id


def _author(world, run, **key):
    return T.turn_author(db, _key(world, acting=run, **key))


# ---------------------------------------------------------------------------
# T10: the turn's author
# ---------------------------------------------------------------------------

class TestWhoseTurn:
    def test_the_person_of_the_turn_never_the_keys_owner(self, world):
        assert _author(world, _row(A, "chat", source_user_id=world.ids[MATE])) == f"user:{world.ids[MATE]}"

    def test_a_workspace_turn_is_its_emails_account(self, world):
        run = _row(A, "public", source_channel=T.PORTAL_SOURCE_CHANNEL, source_user_email=MATE_EMAIL)
        assert _author(world, run) == f"user:{world.ids[MATE]}"

    @pytest.mark.parametrize("trigger", ["schedule", T.SCHEDULE_RETRY_TRIGGER])
    def test_a_schedules_own_run_and_its_retry(self, world, trigger):
        sid = _schedule(world).id
        # A retry keeps the person of the run it retries as attribution only (#1970).
        person = {"source_user_id": world.ids[MATE]} if trigger == T.SCHEDULE_RETRY_TRIGGER else {}
        run = _scheduled(sid, trigger, **person)
        assert _author(world, run) == f"schedule:{sid}"

    def test_run_now_is_the_person_who_pressed_it(self, world):
        run = _scheduled(_schedule(world).id, "manual", source_user_id=world.ids[MATE])
        assert _author(world, run) == f"user:{world.ids[MATE]}"

    def test_a_continuation_is_the_turn_it_continues(self, world):
        origin = _row(A, "chat", source_user_id=world.ids[MATE])
        _end(origin)
        run = _row(A, "operator_response", continues_execution_id=origin)
        assert _author(world, run) == f"user:{world.ids[MATE]}"

    @pytest.mark.parametrize("fields", [
        pytest.param({"triggered_by": "public"}, id="visitor"),
        pytest.param({"triggered_by": "public", "source_channel": T.PORTAL_SOURCE_CHANNEL,
                      "source_user_email": "client-with-no-account@example.com"}, id="client"),
        pytest.param({"triggered_by": "event"}, id="event"),
    ])
    def test_nobody_when_no_account_is_behind_it(self, world, fields):
        fields = dict(fields)
        assert _author(world, _row(A, fields.pop("triggered_by"), **fields)) == "nobody"

    def test_an_admin_acting_as_the_agent_is_that_admin(self, world):
        admin = User(id=world.ids[STRANGER], username="root", email=None, role="admin", mcp_scope="user")
        admin._act_as_agent = A
        assert T.turn_author(db, admin) == f"user:{world.ids[STRANGER]}"


class TestNotKnownIsNeverNobody:
    def test_no_header_manual_unknown_and_foreign(self, world):
        foreign = _row(B, "chat", source_user_id=world.ids[MATE])
        for run in (None, "manual", "no-such-run", foreign):
            assert _author(world, run) is None, run

    def test_a_finished_turn(self, world):
        run = _row(A, "chat", source_user_id=world.ids[MATE])
        _end(run)
        assert _author(world, run) is None

    def test_a_person_is_not_acting_in_a_turn(self, world):
        run = _row(A, "chat", source_user_id=world.ids[MATE])
        person = User(id=world.ids[OWNER], username=OWNER, email=OWNER_EMAIL, role="operator")
        person._acting_execution_id = run
        assert T.turn_author(db, person) is None and T.turn_author(db, None) is None

    def test_a_continuation_with_no_link_or_an_unreadable_one(self, world):
        assert _author(world, _row(A, "operator_response")) is None
        assert _author(world, _row(A, "operator_response", continues_execution_id="pruned")) is None

    def test_a_schedule_that_is_gone(self, world):
        assert _author(world, _scheduled("deleted")) is None

    def test_a_matched_account_that_is_gone(self, world):
        run = _row(A, sorted(T.DOOR_TRIGGERS)[0], source_matched_user_id=987654)
        assert _author(world, run) is None

    def test_a_read_that_fails(self, world, monkeypatch):
        run = _row(A, "public", source_channel=T.PORTAL_SOURCE_CHANNEL, source_user_email=MATE_EMAIL)

        def down(*_a, **_k):
            raise RuntimeError("down")
        monkeypatch.setattr(db, "get_user_by_email", down)
        assert _author(world, run) is None
        monkeypatch.setattr(db, "get_turn_attribution", down)
        assert _author(world, run) is None


# ---------------------------------------------------------------------------
# T11: written with the ending, read by a person, by nobody else
# ---------------------------------------------------------------------------

@pytest.fixture
def announced(monkeypatch):
    """The audit rows the sink hands over, and no background work."""
    from services import ask_service, operator_resume_service
    rows = []
    monkeypatch.setattr(ask_service, "_ended", lambda event, audit, trigger: rows.extend(audit))
    monkeypatch.setattr(operator_resume_service, "spawn_on_loop", lambda work: None)
    return rows


def _raise(world, acting=None, **over):
    from services import ask_service
    rid = f"r-{uuid.uuid4().hex[:10]}"
    ask_service.raise_ask(A, {"request_id": rid, "type": "question", "title": "T", "question": "Q?", **over},
                          raised_by="agent", channel="mcp", actor_user=_key(world, acting=acting))
    return rid


def _stored(rid):
    return db.get_operator_queue_item_for_agent_by_request_id(A, rid)


def _views(user, row):
    from routers import operator_queue as r
    return r._for_principal([row], user)[0]


class TestTheEndingCarriesIt:
    def test_a_withdraw(self, world, announced):
        from services import ask_service
        rid = _raise(world)
        run = _row(A, "chat", source_user_id=world.ids[MATE])
        ask_service.withdraw(A, rid, "no longer needed", actor_user=_key(world, acting=run))
        row = _stored(rid)
        assert (row["disposed_by"], row["ended_for"]) == ("agent", f"user:{world.ids[MATE]}")
        assert announced[0]["details"]["ended_for"] == f"user:{world.ids[MATE]}"

    def test_a_replace_names_it_on_the_old_ask_only(self, world, announced):
        old = _raise(world)
        new = _raise(world, acting=_row(A, "chat", source_user_id=world.ids[MATE]), replaces=old)
        assert _stored(old)["ended_for"] == f"user:{world.ids[MATE]}"
        assert _stored(new)["ended_for"] is None
        assert announced[0]["details"]["ended_for"] == f"user:{world.ids[MATE]}"

    def test_not_known_still_withdraws(self, world, announced):
        from services import ask_service
        rid = _raise(world)
        out = ask_service.withdraw(A, rid, "no longer needed", actor_user=_key(world))
        assert out["status"] == "withdrawn" and _stored(rid)["ended_for"] is None
        assert "ended_for" not in announced[0]["details"]


class TestWhoReadsIt:
    @pytest.fixture
    def withdrawn(self, world, announced):
        from services import ask_service

        def make(run):
            rid = _raise(world)
            ask_service.withdraw(A, rid, "no longer needed", actor_user=_key(world, acting=run))
            return _stored(rid)
        return make

    def _person(self, world, name, email):
        return User(id=world.ids[name], username=name, email=email, role="creator")

    def test_the_owner_reads_the_person(self, world, withdrawn):
        row = withdrawn(_row(A, "chat", source_user_id=world.ids[MATE]))
        view = _views(self._person(world, OWNER, OWNER_EMAIL), row)
        assert view["ended_turn"] == {"kind": "person", "name": MATE_EMAIL}
        assert "ended_for" not in view

    def test_somebody_else_reads_that_it_was_a_person_and_their_own_name(self, world, withdrawn):
        mate = self._person(world, MATE, MATE_EMAIL)
        theirs = withdrawn(_row(A, "chat", source_user_id=world.ids[MATE]))
        others = withdrawn(_row(A, "chat", source_user_id=world.ids[OWNER]))
        assert _views(mate, theirs)["ended_turn"]["name"] == MATE_EMAIL
        assert _views(mate, others)["ended_turn"] == {"kind": "person", "name": None}

    def test_a_schedule_nobody_and_not_known(self, world, withdrawn):
        me = self._person(world, OWNER, OWNER_EMAIL)
        nightly = withdrawn(_scheduled(_schedule(world).id))
        assert _views(me, nightly)["ended_turn"] == {"kind": "schedule", "name": "Nightly close"}
        assert _views(me, withdrawn(_row(A, "public")))["ended_turn"] == {"kind": "nobody", "name": None}
        assert _views(me, withdrawn(None))["ended_turn"] is None

    def test_a_deleted_account_is_a_person_without_a_name(self, world, withdrawn):
        row = {**withdrawn(None), "ended_for": "user:987654"}
        assert _views(self._person(world, OWNER, OWNER_EMAIL), row)["ended_turn"] == {
            "kind": "person", "name": None}

    def test_a_page_reads_each_name_once(self, world, withdrawn, monkeypatch):
        """The list is polled: one read per name, not one per card (#4672)."""
        from routers import operator_queue as r
        run = _row(A, "chat", source_user_id=world.ids[MATE])
        rows = [withdrawn(run) for _ in range(4)]
        read, reads = r.db.get_user_by_id, []
        # On the object, not its class: an attribute another test left on it wins.
        monkeypatch.setattr(r.db, "get_user_by_id", lambda uid: reads.append(uid) or read(uid),
                            raising=False)
        views = r._for_principal(rows, self._person(world, OWNER, OWNER_EMAIL))
        assert [v["ended_turn"]["name"] for v in views] == [MATE_EMAIL] * 4
        assert reads.count(world.ids[MATE]) == 1

    def test_the_item_and_the_agents_list_say_it(self, world, withdrawn):
        import asyncio

        from routers import operator_queue as r
        row = withdrawn(_row(A, "chat", source_user_id=world.ids[MATE]))
        me = self._person(world, OWNER, OWNER_EMAIL)
        one = asyncio.run(r.get_queue_item(row["id"], current_user=me))
        page = asyncio.run(r.get_agent_queue_items(A, status=None, limit=50, current_user=me))
        assert one["ended_turn"] == {"kind": "person", "name": MATE_EMAIL}
        assert [i["ended_turn"] for i in page["items"] if i["id"] == row["id"]] == [one["ended_turn"]]

    def test_no_agent_and_no_workspace_client_reads_it(self, world, withdrawn):
        from client_portal.asks import service as portal
        from routers import operator_queue as r
        row = withdrawn(_row(A, "chat", source_user_id=world.ids[MATE]))
        machine = _views(_key(world), row)
        client = portal._project(row).model_dump()
        for view in (machine, client):
            assert "ended_for" not in json.dumps(view, default=str)
            assert "ended_turn" not in view and f"user:{world.ids[MATE]}" not in json.dumps(view, default=str)
        assert "ended_for" not in r._READBACK_FIELDS


# ---------------------------------------------------------------------------
# T17: both migration tracks
# ---------------------------------------------------------------------------

class TestTheColumn:
    def test_an_existing_sqlite_table_gains_it_once(self):
        import sqlite3
        from db import migrations
        names = [name for name, _fn in migrations.MIGRATIONS]
        assert names.count("operator_queue_ended_for") == 1
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE operator_queue (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO operator_queue VALUES ('old')")
        for _ in range(2):
            dict(migrations.MIGRATIONS)["operator_queue_ended_for"](conn.cursor(), conn)
        assert conn.execute("SELECT id, ended_for FROM operator_queue").fetchall() == [("old", None)]

    def test_the_postgres_revision_adds_the_same_column(self, monkeypatch):
        import importlib.util
        from types import SimpleNamespace
        path = _BACKEND / "migrations" / "versions" / "0133_operator_queue_ended_for.py"
        spec = importlib.util.spec_from_file_location("rev_ended_for", path)
        rev = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rev)
        ran = []
        monkeypatch.setattr(rev, "op", SimpleNamespace(execute=ran.append))
        rev.upgrade()
        assert re.fullmatch(r"ALTER TABLE operator_queue ADD COLUMN IF NOT EXISTS ended_for TEXT", ran[0])
        assert len(ran) == 1
