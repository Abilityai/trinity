"""A username is never an email (abilityai/trinity-enterprise#1670).

An account may have no email (the built-in admin usually has none) and a
username is free text, so it can read as another person's address. Before this,
`email or username` stood wherever a person was named: an admin whose username
was somebody's address passed that person's answer fence, and a turn they
started was recorded, remembered and audited as that person's.

Pinned here: the person ending an ask has an email or none; what an admin may do
by ROLE stays; every label says who it was without reading as an address; and
every writer of `source_user_email` goes through `utils.person_label`.
"""
from __future__ import annotations

import ast
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
for _path in (str(Path(__file__).resolve().parent), str(_BACKEND)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

pytestmark = pytest.mark.unit

from test_ent1629_primary_answer_fence import (  # noqa: E402,F401 — fixtures + harness
    _provide, _raise, _seat, _uniq, agent, owner, people, reach, real_db, roster, routes, sink,
)


def _user(**kw):
    from models import User
    return User(**kw)


def _as_admin_named(username, email=None):
    """An instance admin with this username, as the routes see it."""
    import test_ent1629_primary_answer_fence as harness
    from models import User
    harness._PRINCIPAL["user"] = User(id=77, username=username, email=email, role="admin")


# ---------------------------------------------------------------------------
# T13: the fence, and what an admin keeps by role
# ---------------------------------------------------------------------------

class TestAnAdminNamedAsSomebodysAddress:
    @pytest.mark.parametrize("to,seat_of", [("primary", "alice"), ("approver", "dave")])
    def test_is_refused_on_every_fenced_ask(self, routes, agent, people, owner, to, seat_of):
        owner[agent] = people["owner"]
        _seat(people)
        uid = _raise(agent, to=to)["id"]
        _as_admin_named(people[seat_of])
        res = routes.respond(uid)
        assert res.status_code == 403, res.text
        assert res.json()["detail"]["code"] == "not_addressee"
        assert routes.db.get_operator_queue_item(uid)["status"] == "pending"

    def test_is_refused_on_a_card_addressed_to_the_owner(self, routes, agent, people, owner):
        owner[agent] = people["owner"]
        _seat(people, primary=[])
        uid = _raise(agent)["id"]
        _as_admin_named(people["owner"])
        assert routes.respond(uid).status_code == 403

    def test_the_card_offers_them_no_control(self, routes, agent, people, owner):
        owner[agent] = people["owner"]
        _seat(people)
        uid = _raise(agent)["id"]
        _as_admin_named(people["alice"])
        row = routes.client.get(f"/api/operator-queue/{uid}").json()
        assert row["addressed"]["can_decide"] is False

    def test_still_answers_a_question_by_role_and_is_named_as_an_admin(
            self, routes, agent, people, owner):
        owner[agent] = people["owner"]
        _seat(people)
        uid = _raise(agent, kind="question")["id"]
        _as_admin_named(people["alice"])
        res = routes.respond(uid, "yes")
        assert res.status_code == 200, res.text
        row = routes.db.get_operator_queue_item(uid)
        assert row["responded_by_email"] == f"admin:{people['alice']}"
        assert str(row["responded_by_id"]) == "77"
        (event,) = routes.sink.events
        assert (event.actor_email, event.actor_user_id) == (f"admin:{people['alice']}", "77")

    def test_the_audit_row_names_them_the_same_way(self):
        from services import ask_service
        actor = ask_service.Actor(email=None, user=_user(id=1, username="root", role="admin"))
        assert ask_service._actor_fields(actor)["actor_email"] == "admin:root"

    def test_still_cancels_a_fenced_card_with_a_reason(self, routes, agent, people, owner):
        owner[agent] = people["owner"]
        from services import ask_service
        # A gate approval: the ending an admin may only escalate, with a reason.
        rid = f"gate-project-agent-{agent[-6:]}"
        ask_service.raise_ask(
            agent, {"request_id": rid, "type": "approval", "title": "Run it?", "question": "?",
                    "options": ["Approve", "Decline"]},
            raised_by="gate", channel="gate", addressees=[people["alice"]],
            to_role_override="primary", attach_chat=False, platform_context={"workspace_decider_seat": "primary"})
        (uid,) = [r["id"] for r in routes.db.list_operator_queue_items(agent_name=agent)
                  if r["request_id"] == rid]
        _as_admin_named("root")
        url = f"/api/operator-queue/{uid}/cancel"
        assert routes.client.post(url, json={}).status_code >= 400
        assert routes.client.post(url, json={"reason": "stale"}).status_code == 200
        assert routes.db.get_operator_queue_item(uid)["disposed_by_email"] == "admin:root"
        # Never None: None means the platform ended it.
        assert routes.sink.events[0].actor_email == "admin:root"


class TestTheLabel:
    def _label(self, email=None, **user):
        from services import ask_service
        return ask_service._actor_label(ask_service.Actor(
            email=email, user=_user(**user) if user else None))

    def test_the_words(self):
        assert self._label("a@example.com") == "a@example.com"
        assert self._label(id=1, username="root", role="admin", email=None) == "admin:root"
        assert self._label(id=2, username="sam", role="user", email=None) == "sam"
        assert self._label(id=3, username="b@example.com", role="user", email=None) == "account:3"


# ---------------------------------------------------------------------------
# T15: the writers of `source_user_email`
# ---------------------------------------------------------------------------

def _reads_username(expr):
    return any(isinstance(n, ast.Attribute) and n.attr == "username" for n in ast.walk(expr))


class TestTheRecordedPerson:
    def test_a_username_that_reads_as_an_address_is_written_as_the_account(self):
        from utils.person_label import recorded_email
        user = SimpleNamespace(id=9, username="bob@example.com", email=None)
        assert recorded_email(user) == "account:9"
        assert recorded_email({"id": 9, "username": "bob@example.com", "email": ""}) == "account:9"

    def test_an_email_and_a_plain_username_are_unchanged(self):
        from utils.person_label import recorded_email
        assert recorded_email(SimpleNamespace(id=1, username="admin", email=None)) == "admin"
        assert recorded_email(SimpleNamespace(id=1, username="bob@example.com",
                                              email="bob@example.com")) == "bob@example.com"
        assert recorded_email({}) is None

    def test_an_acting_turns_person_is_recorded_the_same_way(self, monkeypatch):
        from services import turn_tier_service as T
        monkeypatch.setattr(T, "acting_turn", lambda db, p: ("e", T.PERSON, 9))
        monkeypatch.setattr(T, "_is_the_owners_own", lambda acting: False)
        db = SimpleNamespace(get_user_by_id=lambda uid: {"id": 9, "username": "bob@example.com",
                                                         "email": None})
        assert T.turn_origin_email(db, object(), "owner@example.com") == "account:9"

    def test_the_turn_carries_nobody_elses_memory(self):
        from services import memory_subject
        from utils.person_label import recorded_email
        row = SimpleNamespace(triggered_by="chat", schedule_id=None, source_channel_client=None,
                              source_user_email=recorded_email(
                                  SimpleNamespace(id=9, username="bob@example.com", email=None)))
        assert memory_subject.resolve(row).user_email is None

    def test_an_account_id_names_no_other_persons_memory(self, monkeypatch):
        """The same turn found by its account, and a rating of that account."""
        from services import memory_service as M
        account = {"id": 9, "username": "bob@example.com", "email": None}
        monkeypatch.setattr(M, "db", SimpleNamespace(get_user_by_id=lambda uid: account))
        assert M._person_email(9) is None
        monkeypatch.setattr(M.memory_subject, "shared_memory_turn", lambda e: SimpleNamespace(person=9))
        assert M._rated_as_the_addressee(object(), "bob@example.com") is False
        account["email"] = "Bob@example.com"
        assert M._person_email(9) == "bob@example.com"
        assert M._rated_as_the_addressee(object(), "bob@example.com") is True

    def test_it_opens_no_a2a_door_named_for_that_address(self, monkeypatch):
        import routers.a2a as a2a
        from fastapi import HTTPException
        monkeypatch.setattr(a2a, "db", SimpleNamespace(
            get_a2a_exposed=lambda n: True, can_user_access_agent=lambda u, n: True))
        monkeypatch.setattr(a2a, "agent_may_reach", lambda u, n: True)
        monkeypatch.setattr(a2a.a2a_gate, "check_inbound_allowed",
                            lambda n, who: who in ("bob@example.com", "ci-bot"))
        with pytest.raises(HTTPException) as exc:
            a2a._authorize_inbound(SimpleNamespace(id=9, username="bob@example.com", email=None), "a")
        assert exc.value.status_code == 403
        for user in (SimpleNamespace(id=1, username="x", email="bob@example.com"),
                     SimpleNamespace(id=2, username="ci-bot", email=None)):
            a2a._authorize_inbound(user, "a")

    def test_no_writer_falls_back_to_the_username(self):
        """Every `source_user_email=` (and the names that feed one) goes through
        the helper; a bare `email or username` there is the defect."""
        feeds = {"source_user_email", "initiator_email"}
        bad = []
        for path in _BACKEND.rglob("*.py"):
            rel = path.relative_to(_BACKEND).as_posix()
            if rel.startswith(("enterprise/", "venv/", ".venv/")):
                continue
            tree = ast.parse(path.read_text())
            # A name filled from `… or x.username` carries it into the keyword.
            tainted = {t.id for n in ast.walk(tree) if isinstance(n, ast.Assign)
                       and isinstance(n.value, ast.BoolOp) and _reads_username(n.value)
                       for t in n.targets if isinstance(t, ast.Name)} & {"user_email", "caller_email"}
            if rel == "services/chat_execution_service.py":
                tainted -= {"user_email"}   # `run_async_task`'s parameter, filled by the helper
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                for kw in node.keywords:
                    if kw.arg in feeds and (_reads_username(kw.value) or any(
                            isinstance(n, ast.Name) and n.id in tainted
                            for n in ast.walk(kw.value))):
                        bad.append(f"{rel}:{node.lineno}")
        assert bad == []


# ---------------------------------------------------------------------------
# T16: the gate's requester key
# ---------------------------------------------------------------------------

def test_the_requester_key_of_an_account_never_reads_as_a_person():
    from models import User
    from services import skill_gate_service as sgs
    nameless = sgs.requester_from_principal(
        User(id=9, username="bob@example.com", email=None, role="admin"))
    bob = sgs.requester_from_principal(
        User(id=4, username="bob", email="bob@example.com", role="user"))
    assert (nameless.key, bob.key) == ("account:9", "person:bob@example.com")
    assert nameless.email is None and nameless.is_person is True
