"""Retrieval memory: the agent scope follows the turn's tier (MEM-002).
Related flow: docs/memory/feature-flows/retrieval-memory.md

The agent scope (`user_email = ''`) is the one store the owner's own turns
share. Only a turn that may set up standing work
(`turn_tier_service.restricts_standing_work` is false) uses it — captured into,
reconciled against, recalled into a headless run, searched by the agent door.
A turn rated below that uses the scope of the person it is rated as, or no
memory when it names no one, its signals disagree or the rating fails. One
helper decides it: `memory_service.turn_scope`.

The same line for Claude Code's shared auto-memory, rated by the row itself.
The owner's own turns keep both on a default agent at all times; a run the
agent's key starts directly loses them only while a turn that holds the shell
but may not set up standing work runs on the key's agent.

Driven over the unit conftest's real SQLite with the ent#1022 suites' fakes: a
bag-of-words hash embedder in place of fastembed (numpy does the vector math)
and a scripted model in place of the extract / reconcile calls. Everything
else — the whose-memory rule, the tier rating, storage, recall, the prompt
block and the search route handler — is the real code.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import uuid
from types import SimpleNamespace

import pytest
from database import db
from db.write_params import ExecutionResult, TaskExecutionFields
from db_models import ScheduleCreate, UserCreate
from fastapi import HTTPException
from models import MemorySearchRequest, User
from services import memory_embeddings as me
from services import memory_service as ms
from services import memory_subject
from services import model_gateway as am
from services import turn_tier_service as tts

pytestmark = pytest.mark.unit

DIM = me.EMBED_DIM
FACT = "The quarterly supplier review is held on the first Tuesday"
OWNER_FACT = "The weekly digest goes to the finance list on Mondays"
MATE_FACT = "Prefers the weekly digest as a short summary"
QUERY = "weekly digest finance mondays"


# --------------------------------------------------------------------------- #
# Fakes (the ent#1022 suites' own)
# --------------------------------------------------------------------------- #

def hash_embed(texts):
    import numpy as np
    out = []
    for text in texts:
        v = np.zeros(DIM, dtype="<f4")
        for word in re.findall(r"\w+", (text or "").casefold()):
            v[int(hashlib.md5(word.encode()).hexdigest(), 16) % DIM] += 1.0
        norm = float(np.linalg.norm(v)) or 1.0
        out.append((v / norm).tolist())
    return out


class ScriptedModel:
    def __init__(self):
        self.extract = [FACT]
        self.reconcile = None
        self.prompts = []

    async def complete(self, purpose, prompt, *, agent_name=None, max_tokens=512, timeout=30.0, model=None,
                       report=None):
        self.prompts.append((purpose, prompt))
        if purpose == "memory.extract":
            return json.dumps(self.extract)
        if purpose == "memory.reconcile":
            return self.reconcile(prompt) if callable(self.reconcile) else None
        return None


@pytest.fixture
def memory_on(monkeypatch):
    db.set_setting(ms.SETTING_ENABLED, "true")
    db.set_setting(ms.SETTING_DAILY_LIMIT, str(ms.DEFAULT_DAILY_LIMIT))
    db.set_setting(ms.SETTING_RECENCY_HALF_LIFE, "")
    monkeypatch.setattr(me, "embed", hash_embed)
    monkeypatch.setattr(me, "availability", lambda: (True, None))
    monkeypatch.setattr(me, "is_loaded", lambda: True)
    monkeypatch.setattr(me, "last_error", lambda: None)
    monkeypatch.setattr(ms, "_redis", lambda: None)
    monkeypatch.setattr(am, "has_platform_key", lambda: True)
    monkeypatch.setattr("services.settings_service.get_anthropic_api_key", lambda: "sk-test-key")
    ms._scope_cache.clear()
    yield
    db.set_setting(ms.SETTING_ENABLED, "false")
    ms._scope_cache.clear()


@pytest.fixture
def model(monkeypatch):
    scripted = ScriptedModel()
    monkeypatch.setattr(am, "complete", scripted.complete)
    return scripted


def _uid(email):
    user = db.get_user_by_username(email)
    return user["id"] if isinstance(user, dict) else user.id


@pytest.fixture
def world():
    """An agent with an owner, a person it is shared with, and an admin."""
    s = uuid.uuid4().hex[:8]
    owner, mate, admin = f"owner-{s}@example.com", f"mate-{s}@example.com", f"admin-{s}@example.com"
    db.create_user(UserCreate(username=owner, email=owner, role="creator", password="x"))
    db.create_user(UserCreate(username=mate, email=mate, role="creator", password="x"))
    db.create_user(UserCreate(username=admin, email=admin, role="admin", password="x"))
    name = f"tier-mem-{s}"
    db.register_agent_owner(name, owner)
    db.share_agent(name, owner, mate)
    return SimpleNamespace(name=name, owner=owner, mate=mate, admin=admin,
                           owner_id=_uid(owner), mate_id=_uid(mate), admin_id=_uid(admin))


def run(coro):
    return asyncio.run(coro)


def turn(w, triggered_by, *, user_id=None, email=None, agent=None, channel_client=None, schedule_id=None,
         message="Please note the supplier review timing.", finished=True):
    fields = TaskExecutionFields(source_user_id=user_id, source_user_email=email, source_agent_name=agent,
                                 source_channel_client=channel_client)
    ex = db.create_task_execution(w.name, message, triggered_by, fields=fields, schedule_id=schedule_id)
    if finished:
        db.update_execution_status(ex.id, "success", ExecutionResult(response="Noted."))
    return ex.id


def facts(w, scope):
    return [r["text"] for r in db.list_memory_facts(w.name, scope, with_embedding=False)]


def seed(w, text, scope=""):
    fid = db.insert_memory_fact(agent_name=w.name, user_email=scope, text=text, text_hash=ms.fact_hash(text),
                                embedding=me.to_bytes(hash_embed([text])[0]), embedding_model="m",
                                source="schedule", execution_id=uuid.uuid4().hex)
    ms._scope_cache.clear()
    return fid


def schedule(w, creator_email):
    sch = db.create_schedule(w.name, creator_email,
                             ScheduleCreate(name=f"s-{uuid.uuid4().hex[:6]}", cron_expression="0 9 * * 1",
                                            message=QUERY))
    assert sch is not None
    return sch.id


def _unreadable(*_args, **_kwargs):
    raise RuntimeError("rating unavailable")


# --------------------------------------------------------------------------- #
# Capture
# --------------------------------------------------------------------------- #

class TestCapture:
    @pytest.mark.parametrize("trigger", ["manual", "mcp"])
    def test_a_shared_persons_task_and_mcp_turns_are_remembered_in_their_own_scope(
            self, world, memory_on, model, trigger):
        ex = turn(world, trigger, user_id=world.mate_id, email=world.mate)
        run(ms.retain_execution(ex))
        assert facts(world, world.mate) == [FACT]
        assert facts(world, ms.AGENT_SCOPE) == []
        extract_prompt = next(p for purpose, p in model.prompts if purpose == "memory.extract")
        assert "User:" in extract_prompt and "Request:" not in extract_prompt

    @pytest.mark.parametrize("who", ["owner", "admin"])
    @pytest.mark.parametrize("trigger", ["manual", "mcp"])
    def test_the_owners_and_an_admins_task_and_mcp_turns_feed_the_agent_scope(
            self, world, memory_on, model, who, trigger):
        ex = turn(world, trigger, user_id=getattr(world, f"{who}_id"), email=getattr(world, who))
        run(ms.retain_execution(ex))
        assert facts(world, ms.AGENT_SCOPE) == [FACT]

    def test_a_same_owner_agent_call_feeds_the_agent_scope(self, world, memory_on, model):
        ex = turn(world, "agent", user_id=world.owner_id, email=world.owner, agent="caller-agent")
        run(ms.retain_execution(ex))
        assert facts(world, ms.AGENT_SCOPE) == [FACT]

    def test_an_agent_call_that_names_nobody_is_not_remembered(self, world, memory_on, model):
        ex = turn(world, "agent", agent="caller-agent")
        run(ms.retain_execution(ex))
        assert facts(world, ms.AGENT_SCOPE) == []
        assert model.prompts == []

    def test_a_seated_persons_task_turn_is_remembered_in_their_own_scope(
            self, world, memory_on, model, monkeypatch):
        monkeypatch.setattr(tts, "_seat_reach_provider",
                            lambda _db, user_id, agent_name: user_id == world.mate_id and agent_name == world.name)
        ex = turn(world, "manual", user_id=world.mate_id, email=world.mate)
        assert tts.turn_actor(db, world.name, ex)[1] == tts.SEAT
        run(ms.retain_execution(ex))
        assert facts(world, world.mate) == [FACT]
        assert facts(world, ms.AGENT_SCOPE) == []

    def test_a_shared_persons_turn_never_rewrites_or_retires_an_agent_scope_fact(
            self, world, memory_on, model):
        seed(world, OWNER_FACT)
        model.extract = ["The weekly digest goes to the finance list on Mondays and Thursdays"]

        def first_listed_is_updated(prompt):
            fid = re.search(r"- \[([^\]]+)\]", prompt).group(1)
            return json.dumps([{"new": 0, "op": "UPDATE", "id": fid, "text": model.extract[0]}])
        model.reconcile = first_listed_is_updated
        ex = turn(world, "manual", user_id=world.mate_id, email=world.mate)
        run(ms.retain_execution(ex))
        assert facts(world, ms.AGENT_SCOPE) == [OWNER_FACT]
        assert facts(world, world.mate) == [model.extract[0]]

    def test_a_turn_whose_address_and_rating_disagree_is_not_remembered(self, world, memory_on, model):
        """A channel address that names the owner on a turn the platform does
        not rate as the owner, and a row stamped with one person's address but
        driven by another: neither uses any scope."""
        slack = turn(world, "slack", channel_client=world.owner)
        mixed = turn(world, "manual", user_id=world.mate_id, email=world.owner)
        for ex in (slack, mixed):
            run(ms.retain_execution(ex))
        assert facts(world, ms.AGENT_SCOPE) == []
        assert facts(world, world.mate) == []
        assert ms.turn_scope(db.get_execution(slack)) is None
        assert ms.turn_scope(db.get_execution(mixed)) is None

    def test_a_rating_failure_stores_nothing(self, world, memory_on, model, monkeypatch):
        monkeypatch.setattr(tts, "turn_actor", _unreadable)
        ex = turn(world, "schedule")
        run(ms.retain_execution(ex))
        assert facts(world, ms.AGENT_SCOPE) == []


# --------------------------------------------------------------------------- #
# Schedules: capture and the headless prompt block
# --------------------------------------------------------------------------- #

class TestSchedules:
    def test_a_run_of_a_schedule_a_shared_person_created_is_theirs(self, world, memory_on, model):
        seed(world, OWNER_FACT)
        sid = schedule(world, world.mate)
        live = turn(world, "schedule", schedule_id=sid, message=QUERY, finished=False)
        assert run(ms.task_memory_block(world.name, live, QUERY)) is None
        done = turn(world, "schedule", schedule_id=sid, message=QUERY)
        run(ms.retain_execution(done))
        assert facts(world, world.mate) == [FACT]
        assert facts(world, ms.AGENT_SCOPE) == [OWNER_FACT]

    def test_a_run_of_the_owners_schedule_keeps_the_agent_scope(self, world, memory_on, model):
        seed(world, OWNER_FACT)
        sid = schedule(world, world.owner)
        live = turn(world, "schedule", schedule_id=sid, message=QUERY, finished=False)
        assert OWNER_FACT in (run(ms.task_memory_block(world.name, live, QUERY)) or "")
        done = turn(world, "schedule", schedule_id=sid, message=QUERY)
        run(ms.retain_execution(done))
        assert sorted(facts(world, ms.AGENT_SCOPE)) == sorted([OWNER_FACT, FACT])

    def test_a_rating_failure_injects_nothing(self, world, memory_on, monkeypatch):
        seed(world, OWNER_FACT)
        live = turn(world, "schedule", message=QUERY, finished=False)
        assert OWNER_FACT in (run(ms.task_memory_block(world.name, live, QUERY)) or "")
        monkeypatch.setattr(tts, "turn_actor", _unreadable)
        assert run(ms.task_memory_block(world.name, live, QUERY)) is None


# --------------------------------------------------------------------------- #
# The agent's search door
# --------------------------------------------------------------------------- #

def _own_key(w):
    return User(id=w.owner_id, username=w.owner, role="creator", email=w.owner, mcp_scope="agent",
                agent_name=w.name, created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")


def _search(w, execution_id):
    from routers.agent_memory import search_retrieval_memory_agent_endpoint
    return run(search_retrieval_memory_agent_endpoint(
        agent_name=w.name, body=MemorySearchRequest(execution_id=execution_id, query=QUERY, k=50),
        current_user=_own_key(w)))


class TestSearchDoor:
    def test_a_shared_persons_running_turn_searches_their_own_scope(self, world, memory_on):
        seed(world, OWNER_FACT)
        seed(world, MATE_FACT, scope=world.mate)
        live = turn(world, "manual", user_id=world.mate_id, email=world.mate, finished=False)
        out = _search(world, live)
        assert out.scope == "person"
        assert [h.text for h in out.hits] == [MATE_FACT]

    def test_beside_a_live_owner_run_the_search_is_ambiguous(self, world, memory_on):
        seed(world, OWNER_FACT)
        live = turn(world, "manual", user_id=world.mate_id, email=world.mate, finished=False)
        turn(world, "schedule", schedule_id=schedule(world, world.owner), finished=False)
        with pytest.raises(HTTPException) as err:
            _search(world, live)
        assert err.value.status_code == 422 and err.value.detail["code"] == "memory_turn_ambiguous"

    def test_the_owners_running_task_turn_still_searches_the_agent_scope(self, world, memory_on):
        seed(world, OWNER_FACT)
        live = turn(world, "manual", user_id=world.owner_id, email=world.owner, finished=False)
        out = _search(world, live)
        assert out.scope == "agent" and [h.text for h in out.hits] == [OWNER_FACT]

    def test_a_turn_that_names_nobody_is_refused_by_name(self, world, memory_on):
        live = turn(world, "agent", agent="caller-agent", finished=False)
        with pytest.raises(HTTPException) as err:
            _search(world, live)
        assert err.value.status_code == 422 and err.value.detail["code"] == "memory_no_subject"


# --------------------------------------------------------------------------- #
# What stays as it was
# --------------------------------------------------------------------------- #

def test_the_whose_memory_table_is_unchanged(world):
    """The MEM-001 write door reads `memory_subject.resolve`; it is not moved."""
    for trigger in ("manual", "mcp", "agent"):
        ex = db.get_execution(turn(world, trigger, user_id=world.mate_id, email=world.mate))
        subject = memory_subject.resolve(ex)
        assert (subject.kind, subject.reason) == (memory_subject.AGENT, memory_subject.REASON_HEADLESS)


# --------------------------------------------------------------------------- #
# Claude Code's shared auto-memory on a schedule's own fire
# --------------------------------------------------------------------------- #

class TestAutoMemoryOnScheduleFires:
    def _keeps(self, w, ex_id):
        return memory_subject.keeps_shared_auto_memory(db.get_execution(ex_id), w.owner, w.owner_id)

    def test_a_cron_run_of_a_schedule_a_shared_person_created_keeps_none(self, world):
        sid = schedule(world, world.mate)
        assert self._keeps(world, turn(world, "schedule", schedule_id=sid)) is False
        assert self._keeps(world, turn(world, "webhook", schedule_id=sid)) is False
        assert self._keeps(world, turn(world, "retry", schedule_id=sid)) is False

    def test_the_owners_schedule_keeps_it_on_its_own_fires(self, world):
        sid = schedule(world, world.owner)
        assert self._keeps(world, turn(world, "schedule", schedule_id=sid)) is True
        assert self._keeps(world, turn(world, "retry", schedule_id=sid)) is True

    def test_an_unreadable_schedule_keeps_none(self, world):
        assert self._keeps(world, turn(world, "schedule", schedule_id="no-such-schedule")) is False


# --------------------------------------------------------------------------- #
# The same line for every rating the change relies on
# --------------------------------------------------------------------------- #

class TestTheLineItself:
    def test_a_visitor_with_the_shell_still_uses_no_shared_memory(self, world, memory_on, model, monkeypatch):
        """`visitor_shell` gives a visitor the shell, never the agent's shared
        memory: the line is the standing-work one, not the shell's."""
        monkeypatch.setattr(tts, "visitor_shell_allowed", lambda _db, _name: True)
        seed(world, OWNER_FACT)
        ex = turn(world, "mcp")                                    # a keyless MCP connection: a visitor's door
        assert tts.turn_actor(db, world.name, ex)[:2] == (tts.SHARE, tts.VISITOR)
        assert memory_subject.resolve(db.get_execution(ex)).kind == memory_subject.AGENT
        assert ms.turn_scope(db.get_execution(ex)) is None
        run(ms.retain_execution(ex))
        assert facts(world, ms.AGENT_SCOPE) == [OWNER_FACT]
        assert memory_subject.keeps_shared_auto_memory(db.get_execution(ex), world.owner, world.owner_id) is False

    def test_a_row_that_names_nobody_outside_a_visitors_door_uses_no_shared_memory(
            self, world, memory_on, model, monkeypatch):
        """A call another agent sent that names nobody came in through no
        visitor's door: a shared person with nobody behind it, `visitor_shell`
        or not."""
        monkeypatch.setattr(tts, "visitor_shell_allowed", lambda _db, _name: True)
        seed(world, OWNER_FACT)
        ex = turn(world, "agent", agent="caller-agent")
        assert tts.turn_actor(db, world.name, ex) == (tts.SHARE, tts.PERSON, None)
        assert ms.turn_scope(db.get_execution(ex)) is None
        run(ms.retain_execution(ex))
        assert facts(world, ms.AGENT_SCOPE) == [OWNER_FACT]
        assert memory_subject.keeps_shared_auto_memory(db.get_execution(ex), world.owner, world.owner_id) is False

    def test_an_account_with_no_email_address_gets_no_scope_keyed_by_its_name(self, world, memory_on, model):
        s = uuid.uuid4().hex[:6]
        name = f"plainname{s}"
        db.create_user(UserCreate(username=name, role="creator", password="x"))
        db.share_agent(world.name, world.owner, name)
        ex = turn(world, "manual", user_id=_uid(name), email=name)
        assert ms.turn_scope(db.get_execution(ex)) is None
        run(ms.retain_execution(ex))
        assert facts(world, ms.AGENT_SCOPE) == [] and facts(world, name) == []

    def test_the_owners_public_link_turn_the_door_matched_uses_the_agent_scope(self, world, memory_on, model):
        ex = db.create_task_execution(world.name, "Please note the supplier review timing.", "public",
                                      fields=TaskExecutionFields(source_user_email=world.owner,
                                                                 source_matched_user_id=world.owner_id))
        db.update_execution_status(ex.id, "success", ExecutionResult(response="Noted."))
        assert ms.turn_scope(db.get_execution(ex.id)) == ms.AGENT_SCOPE
        run(ms.retain_execution(ex.id))
        assert facts(world, ms.AGENT_SCOPE) == [FACT]


class TestLiveTurnCheck:
    def test_an_owner_turn_beside_a_shared_persons_live_chat_turn_is_ambiguous(self, world):
        """Both directions: the owner's search or note write is refused while a
        shared person's Chat-tab turn runs on the same agent."""
        turn(world, "manual", user_id=world.mate_id, email=world.mate, finished=False)
        owner_turn = db.create_task_execution(
            world.name, "Hello", "public",
            fields=TaskExecutionFields(source_user_email=world.owner, source_channel="portal")).id
        assert ms.turn_scope(db.get_execution(owner_turn)) == ms.AGENT_SCOPE
        assert ms.another_live_scope(world.name, owner_turn, ms.AGENT_SCOPE) is True

    def test_the_owners_turn_alone_is_not_ambiguous(self, world):
        owner_turn = turn(world, "manual", user_id=world.owner_id, email=world.owner, finished=False)
        assert ms.another_live_scope(world.name, owner_turn, ms.AGENT_SCOPE) is False

    def test_the_note_door_judges_both_turns_by_the_same_rule(self, world):
        """The MEM-001 door compares the scope of the turn it is asked to
        write for with its neighbours' by the same rule (`turn_scope`), so the
        answer does not depend on which of two live turns names itself: the
        owner's Workspace turn and a one-to-one Slack turn carrying the
        owner's address (which the platform does not rate as the owner) refuse
        each other."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from routers import public_memory
        app = FastAPI()
        app.include_router(public_memory.router)
        client = TestClient(app)
        key = db.create_agent_mcp_api_key(world.name, world.owner).api_key
        workspace = db.create_task_execution(
            world.name, "Hello", "public",
            fields=TaskExecutionFields(source_user_email=world.owner, source_channel="portal")).id
        slack = turn(world, "slack", channel_client=world.owner, email=world.owner, finished=False)
        assert ms.turn_scope(db.get_execution(workspace)) == ms.AGENT_SCOPE
        assert ms.turn_scope(db.get_execution(slack)) is None
        for named in (workspace, slack):
            resp = client.post(f"/api/agents/{world.name}/user-memory",
                               json={"execution_id": named, "memory_text": "Prefers invoices as PDF."},
                               headers={"Authorization": f"Bearer {key}"})
            assert resp.status_code == 422, resp.text
            assert resp.json()["detail"]["code"] == "memory_turn_ambiguous", resp.text
        assert db.get_public_user_memory_agent_notes(world.name, world.owner) == ""


# --------------------------------------------------------------------------- #
# Claude Code's shared auto-memory follows the row's own rating
# --------------------------------------------------------------------------- #

def _seat_on(monkeypatch, w):
    monkeypatch.setattr(tts, "_seat_reach_provider",
                        lambda _db, user_id, agent_name: user_id == w.mate_id and agent_name == w.name)


def _addressed(w, sid, to, *, trigger="schedule", user_id=None, email=None):
    """A schedule's run stamped with a Workspace destination (a seat run)."""
    ex = turn(w, trigger, schedule_id=sid, message=QUERY, finished=False, user_id=user_id, email=email)
    db.stamp_execution_channel_context(ex, source_channel="portal", source_channel_chat_id="sess-1",
                                       source_channel_client=to)
    return ex


class TestAutoMemoryAgreesWithRetrieval:
    def _keeps(self, w, ex_id):
        return memory_subject.keeps_shared_auto_memory(db.get_execution(ex_id), w.owner, w.owner_id)

    def _rows(self, w):
        own, mates = schedule(w, w.owner), schedule(w, w.mate)
        return {
            "owner-cron": turn(w, "schedule", schedule_id=own),
            "owner-retry": turn(w, "retry", schedule_id=own),
            "owner-webhook": turn(w, "webhook", schedule_id=own),
            "mate-cron": turn(w, "schedule", schedule_id=mates),
            "owner-runs-own-now": turn(w, "manual", schedule_id=own, user_id=w.owner_id, email=w.owner),
            "owner-runs-mates-now": turn(w, "manual", schedule_id=mates, user_id=w.owner_id, email=w.owner),
            "mate-runs-owners-now": turn(w, "manual", schedule_id=own, user_id=w.mate_id, email=w.mate),
            "mates-schedule-to-owner": _addressed(w, mates, w.owner),
            "owners-schedule-to-owner": _addressed(w, own, w.owner),
            "owners-schedule-to-mate": _addressed(w, own, w.mate),
        }

    def test_every_schedule_row_keeps_auto_memory_exactly_when_retrieval_uses_the_agent_scope(self, world):
        """Wherever retrieval memory names a scope for the row (a retry is
        never captured, so it names none and is judged by its own rating)."""
        compared = 0
        for label, ex in self._rows(world).items():
            row = db.get_execution(ex)
            if memory_subject.resolve(row).kind == memory_subject.SKIP:
                continue
            compared += 1
            assert self._keeps(world, ex) == (ms.turn_scope(row) == ms.AGENT_SCOPE), label
        assert compared == 9

    def test_the_owners_own_runs_keep_it(self, world):
        rows = self._rows(world)
        for label in ("owner-cron", "owner-retry", "owner-webhook", "owner-runs-own-now",
                      "owner-runs-mates-now", "owners-schedule-to-owner"):
            assert self._keeps(world, rows[label]) is True, label

    def test_a_shared_persons_run_now_of_the_owners_schedule_is_rated_by_its_own_row(self, world):
        """Run now is open only to the agent's owner and admins; a Run now row
        that carried a shared person is rated as that person."""
        rows = self._rows(world)
        assert self._keeps(world, rows["mate-runs-owners-now"]) is False
        assert ms.turn_scope(db.get_execution(rows["mate-runs-owners-now"])) == world.mate

    def test_a_schedule_a_seated_person_created_keeps_none(self, world, monkeypatch):
        _seat_on(monkeypatch, world)
        sid = schedule(world, world.mate)
        ex = turn(world, "schedule", schedule_id=sid)
        assert tts.turn_actor(db, world.name, ex)[:2] == (tts.OWNER, tts.SEAT)
        assert self._keeps(world, ex) is False
        assert ms.turn_scope(db.get_execution(ex)) == world.mate

    def test_a_rating_failure_turns_it_off(self, world, monkeypatch):
        ex = turn(world, "schedule", schedule_id=schedule(world, world.owner))
        assert self._keeps(world, ex) is True
        monkeypatch.setattr(tts, "turn_actor", _unreadable)
        assert self._keeps(world, ex) is False

    def test_the_dispatch_wires_send_the_rows_own_answer(self, world):
        from services import task_execution_service as tes
        rows = self._rows(world)
        assert tes.auto_memory_off_for_row(world.name, db.get_execution(rows["mate-runs-owners-now"])) is True
        assert tes.auto_memory_off_for_row(world.name, db.get_execution(rows["owner-runs-own-now"])) is False
        assert tes.auto_memory_off_for_row(world.name, vars(db.get_execution(rows["owner-cron"]))) is False

    def test_the_owners_unmatched_channel_turn_keeps_none(self, world):
        """A one-to-one turn whose address is the owner's but which the door
        did not match (a Slack profile address, a chat link past its age)."""
        for channel in ("slack", "telegram", "whatsapp"):
            ex = turn(world, channel, channel_client=world.owner, email=world.owner)
            assert self._keeps(world, ex) is False, channel

    @pytest.mark.parametrize("trigger", ["telegram", "public"])
    def test_the_pull_claim_carries_what_the_rating_reads(self, world, trigger):
        """The owner's turn whose door matched the owner keeps auto-memory on
        the pull wire as on the push wire: the claimed row carries every
        column the rating reads."""
        from db.engine import get_engine
        from services import pull_coordination_service as pcs
        from services import task_execution_service as tes
        from sqlalchemy import text as sql
        ex = db.create_task_execution(world.name, QUERY, trigger, fields=TaskExecutionFields(
            source_user_email=world.owner, source_channel_client=world.owner if trigger != "public" else None,
            source_matched_user_id=world.owner_id)).id
        assert tes.auto_memory_off_for_row(world.name, db.get_execution(ex)) is False
        with get_engine().begin() as conn:
            conn.execute(sql("UPDATE schedule_executions SET status = 'queued', queued_at = started_at "
                             "WHERE id = :id"), {"id": ex})
        claimed = db.claim_next_queued(world.name, worker_id=f"{world.name}#w1", lease_seconds=60)
        assert claimed is not None and claimed["id"] == ex
        assert pcs._auto_memory_off(claimed) is False
        assert set(tts.LEDGER_COLUMNS) <= set(claimed)


# --------------------------------------------------------------------------- #
# Every reader asks the same question capture asks
# --------------------------------------------------------------------------- #

def _now_iso(days_ago=0):
    from datetime import UTC, datetime, timedelta
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _account_created(email, days_ago):
    from db.engine import get_engine
    from sqlalchemy import text
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE users SET created_at=:c WHERE username=:u"),
                     {"c": _now_iso(days_ago), "u": email})


def _channel_turn(w, monkeypatch, channel, email, *, link_days=None):
    """One real channel turn through `ChannelMessageRouter._run_agent_task`,
    with the real adapter's identity rule and the real door match. The
    dispatch writes the row from the keywords the router handed it. Returns
    `(row id, the facts the router recalled into the prompt)`."""
    import dataclasses

    import adapters.message_router as mr
    import services.task_execution_service as tes
    from adapters.base import ChannelAdapter, NormalizedMessage
    from adapters.slack_adapter import SlackAdapter
    from adapters.telegram_adapter import TelegramAdapter
    from adapters.whatsapp_adapter import WhatsAppAdapter

    rows, seen = [], {}

    async def dispatch(*, agent_name, message, triggered_by, service=None, **kw):
        names = {f.name for f in dataclasses.fields(TaskExecutionFields)}
        ex = db.create_task_execution(agent_name=agent_name, message=QUERY, triggered_by=triggered_by,
                                      fields=TaskExecutionFields(**{k: v for k, v in kw.items() if k in names}))
        db.update_execution_status(ex.id, "success", ExecutionResult(response="Noted."))
        rows.append(ex.id)
        return SimpleNamespace(status="success", response="Noted.", error=None, cost=0.0,
                               execution_id=ex.id, context_used=None, context_max=None)

    real_block = mr.format_user_memory_block

    def block(memory, retrieved=None):
        seen["retrieved"] = list(retrieved or [])
        return real_block(memory, retrieved=retrieved)

    monkeypatch.setattr(tes, "dispatch_and_await_terminal", dispatch)
    monkeypatch.setattr(mr, "build_voice_capability_prompt", lambda *a, **k: None)
    monkeypatch.setattr(mr, "format_user_memory_block", block)
    adapter = {"telegram": TelegramAdapter, "whatsapp": WhatsAppAdapter, "slack": SlackAdapter}[channel]()
    metadata = {"agent_name": w.name, "chat_type": "private"}
    if channel == "slack":
        metadata["is_dm"] = True
    if link_days is not None:
        metadata[ChannelAdapter.CHAT_LINK_VERIFIED_AT_KEY] = _now_iso(link_days)
    message = NormalizedMessage(sender_id="2001", text=QUERY, channel_id="2001", thread_id=None,
                                timestamp="1", metadata=metadata)
    asyncio.run(mr.ChannelMessageRouter()._run_agent_task(
        adapter, message, w.name, "tok", channel, False, None, None, QUERY, email, [], None))
    return rows[-1], seen.get("retrieved", [])


class TestChannelReader:
    @pytest.mark.parametrize("channel,link_days,uses_agent_scope", [
        ("telegram", 1, True),      # the owner's chat link, /login a day ago: the owner
        ("whatsapp", 1, True),
        ("telegram", 40, False),    # past the chat-link age: rated a visitor
        ("whatsapp", 40, False),
        ("slack", None, False),     # a Slack profile address never names an account
    ])
    def test_the_owners_direct_message_recalls_exactly_what_it_remembers(
            self, world, memory_on, model, monkeypatch, channel, link_days, uses_agent_scope):
        _account_created(world.owner, 400)
        seed(world, OWNER_FACT)
        ex, recalled = _channel_turn(world, monkeypatch, channel, world.owner, link_days=link_days)
        run(ms.retain_execution(ex))
        assert any(OWNER_FACT in line for line in recalled) is uses_agent_scope
        assert (FACT in facts(world, ms.AGENT_SCOPE)) is uses_agent_scope
        assert (ms.turn_scope(db.get_execution(ex)) == ms.AGENT_SCOPE) is uses_agent_scope

    def test_a_shared_persons_direct_message_keeps_their_own_memory(self, world, memory_on, model, monkeypatch):
        seed(world, OWNER_FACT)
        seed(world, MATE_FACT, scope=world.mate)
        ex, recalled = _channel_turn(world, monkeypatch, "telegram", world.mate, link_days=0)
        assert any(MATE_FACT in line for line in recalled)
        assert not any(OWNER_FACT in line for line in recalled)
        run(ms.retain_execution(ex))
        assert FACT in facts(world, world.mate)


def _seat_run(w, monkeypatch, sid, to):
    """The scheduler's internal execute-task call for a run addressed to `to`,
    with the real seat prompt. Returns `(row id, the system prompt sent)`."""
    from unittest.mock import AsyncMock

    from models import InternalTaskExecutionRequest
    from routers import internal
    from services import cleanup_service

    ex = turn(w, "schedule", schedule_id=sid, message=QUERY, finished=False)
    calls = []

    class _Svc:
        async def execute_task(self, **kw):
            calls.append(kw)
            return SimpleNamespace(execution_id=kw["execution_id"], status="completed", response="ok", cost=0,
                                   context_used=0, context_max=0, session_id=None, error=None)

    def _stamp(execution_id, agent_name, email):
        db.stamp_execution_channel_context(execution_id, source_channel="portal", source_channel_chat_id="sess-1",
                                           source_channel_client=email)
        return "sess-1"

    monkeypatch.setattr(cleanup_service, "is_startup_recovery_complete", lambda: True)
    monkeypatch.setattr(internal, "get_task_execution_service", lambda: _Svc())
    monkeypatch.setattr(internal.idempotency_service, "begin",
                        lambda *a, **k: SimpleNamespace(replay=False, execution_id=None, in_flight=False,
                                                        snapshot=None))
    monkeypatch.setattr(internal.idempotency_service, "attach_execution", lambda *a, **k: None)
    monkeypatch.setattr(internal.idempotency_service, "complete", lambda *a, **k: None)
    monkeypatch.setattr(internal.idempotency_service, "fail", lambda *a, **k: None)
    monkeypatch.setattr(internal.platform_audit_service, "log", AsyncMock())
    monkeypatch.setattr(internal.schedule_workspace_delivery, "resolve_and_stamp", _stamp)
    asyncio.run(internal.execute_task_internal(InternalTaskExecutionRequest(
        agent_name=w.name, message=QUERY, triggered_by="schedule", execution_id=ex,
        deliver_to_workspace_email=to), idempotency_key=None))
    return ex, calls[-1]["system_prompt"] or ""


class TestSeatReader:
    def test_a_colleagues_schedule_addressed_to_the_owner_reads_no_shared_memory(
            self, world, memory_on, monkeypatch):
        seed(world, OWNER_FACT)
        ex, prompt = _seat_run(world, monkeypatch, schedule(world, world.mate), world.owner)
        assert OWNER_FACT not in prompt
        assert ms.turn_scope(db.get_execution(ex)) is None

    def test_the_owners_schedule_addressed_to_the_owner_still_reads_it(self, world, memory_on, monkeypatch):
        seed(world, OWNER_FACT)
        ex, prompt = _seat_run(world, monkeypatch, schedule(world, world.owner), world.owner)
        assert OWNER_FACT in prompt
        assert ms.turn_scope(db.get_execution(ex)) == ms.AGENT_SCOPE

    def test_a_run_addressed_to_a_person_reads_their_own_memory(self, world, memory_on, monkeypatch):
        seed(world, OWNER_FACT)
        seed(world, MATE_FACT, scope=world.mate)
        _ex, prompt = _seat_run(world, monkeypatch, schedule(world, world.owner), world.mate)
        assert MATE_FACT in prompt and OWNER_FACT not in prompt

    def test_a_colleagues_schedule_addressed_to_another_colleague_uses_no_memory(
            self, world, memory_on, model, monkeypatch):
        """The run is rated as the schedule's creator and addressed to someone
        else: the stamped address and the rating name different people, so it
        reads and writes no one's memory."""
        other = f"other-{uuid.uuid4().hex[:6]}@example.com"
        db.create_user(UserCreate(username=other, email=other, role="creator", password="x"))
        db.share_agent(world.name, world.owner, other)
        seed(world, OWNER_FACT)
        seed(world, MATE_FACT, scope=other)
        ex, prompt = _seat_run(world, monkeypatch, schedule(world, world.mate), other)
        assert tts.turn_actor(db, world.name, ex)[2] == world.mate_id
        assert MATE_FACT not in prompt and OWNER_FACT not in prompt
        assert ms.turn_scope(db.get_execution(ex)) is None
        db.update_execution_status(ex, "success", ExecutionResult(response="Noted."))
        run(ms.retain_execution(ex))
        assert facts(world, other) == [MATE_FACT] and facts(world, world.mate) == []
        assert facts(world, ms.AGENT_SCOPE) == [OWNER_FACT]

    def test_a_colleagues_schedule_addressed_to_themselves_reads_their_own_memory(
            self, world, memory_on, monkeypatch):
        seed(world, OWNER_FACT)
        seed(world, MATE_FACT, scope=world.mate)
        ex, prompt = _seat_run(world, monkeypatch, schedule(world, world.mate), world.mate)
        assert MATE_FACT in prompt and OWNER_FACT not in prompt
        assert ms.turn_scope(db.get_execution(ex)) == world.mate


class _AfterTheRead(BaseException):
    """Ends a door's turn where its prompt is composed (not an `Exception`, so
    no fail-open handler on the way swallows it)."""


def _read_spy(monkeypatch, composer_owner, composer_name):
    """Runs the door's real memory read, recording the turn it hands
    `recall_for_turn`, and ends the turn at the composer that receives the
    facts, recording what it was given."""
    seen, composed = [], []
    real = ms.recall_for_turn

    async def spy(turn_, query, **kw):
        seen.append(turn_)
        return await real(turn_, query, **kw)

    def composer(*_args, **kwargs):
        composed.append(list(kwargs.get("retrieved") or ()))
        raise _AfterTheRead()

    monkeypatch.setattr(ms, "recall_for_turn", spy)
    monkeypatch.setattr(composer_owner, composer_name, composer)
    return seen, composed


def _gave_the_composer(composed, who):
    """The owner's prompt gets the agent scope's fact and a shared person's
    their own, each without the other's."""
    lines = " ".join(composed[-1])
    if who == "owner":
        return OWNER_FACT in lines and MATE_FACT not in lines
    return MATE_FACT in lines and OWNER_FACT not in lines


class TestPublicLinkAndWorkspaceReaders:
    """These doors read memory before their row is written: the turn they read
    for must rate as the row they then write (the door match, the portal
    stamp), so the owner keeps the agent scope and a shared person their own."""

    @pytest.mark.parametrize("who", ["owner", "mate"])
    def test_the_public_link_reads_for_the_turn_it_writes(self, world, memory_on, monkeypatch, who):
        from services import public_chat_service as pcs
        seed(world, OWNER_FACT)
        seed(world, MATE_FACT, scope=world.mate)
        email = getattr(world, who)
        link = db.create_public_link(world.name, world.owner, name="Kind")
        link = link if isinstance(link, dict) else link.model_dump()
        db.set_access_policy(world.name, True, False)
        code = db.create_verification(link["id"], email)["code"]
        _ok, _reason, issued = db.verify_code(link["id"], email, code)
        monkeypatch.setattr(pcs, "get_agent_container", lambda name: SimpleNamespace(status="running"))
        seen, composed = _read_spy(monkeypatch, pcs, "format_user_memory_block")
        request = SimpleNamespace(message=QUERY, session_id=None, session_token=issued["session_token"],
                                  async_mode=False, files=None)
        with pytest.raises(_AfterTheRead):
            run(pcs.run_public_chat(link, request, "127.0.0.1"))
        expected = ms.AGENT_SCOPE if who == "owner" else world.mate
        assert ms.turn_scope(seen[-1]) == expected
        assert _gave_the_composer(composed, who), composed

    @pytest.mark.parametrize("who", ["owner", "mate"])
    def test_the_workspace_reads_for_the_turn_it_writes(self, world, memory_on, monkeypatch, who):
        from client_portal import db as portal_db
        from client_portal import service as svc
        from services import session_turn_service
        email = getattr(world, who)
        seed(world, OWNER_FACT)
        seed(world, MATE_FACT, scope=world.mate)
        async def _ready_map(names):
            return {n: "ready" for n in names}

        async def _ready(name):
            return "ready"

        monkeypatch.setattr(svc, "_availability_map", _ready_map)
        monkeypatch.setattr(svc, "_agent_availability", _ready)
        monkeypatch.setattr(svc, "agent_on_roster", lambda a, e, include_owned=False: True)
        monkeypatch.setattr(svc, "_resolve_session_id", lambda a, e, s, **kw: "sess-1")
        monkeypatch.setattr(svc, "_spawn_title_generation", lambda *a, **kw: None)

        async def _no_inbox(agent, email_, message):
            return ([], [], [])

        monkeypatch.setattr(svc, "_collect_inbox_for_turn", _no_inbox)
        monkeypatch.setattr(portal_db, "get_portal_session", lambda *a, **kw: {"title": "t"})
        monkeypatch.setattr(portal_db, "get_portal_messages", lambda *a, **kw: [])
        monkeypatch.setattr(portal_db, "get_portal_thread_window",
                            lambda *a, **kw: portal_db.ThreadWindow(rows=[], truncated=False))
        monkeypatch.setattr(portal_db, "get_platform_rows_since_last_reply", lambda *a, **kw: [])
        monkeypatch.setattr(portal_db, "add_portal_message", lambda *a, **kw: None)
        monkeypatch.setattr(portal_db, "touch_portal_session", lambda *a, **kw: None)
        monkeypatch.setattr(portal_db, "get_cached_claude_session_id", lambda sid: None)
        monkeypatch.setattr(session_turn_service, "supports_session_resume", lambda a: True)
        seen, composed = _read_spy(monkeypatch, svc, "_build_portal_system_prompt")
        with pytest.raises(_AfterTheRead):
            run(svc.portal_chat(world.name, QUERY, email, "sess-1"))
        expected = ms.AGENT_SCOPE if who == "owner" else world.mate
        assert ms.turn_scope(seen[-1]) == expected
        assert _gave_the_composer(composed, who), composed


def _record_threads(monkeypatch, threads, owner, name):
    """Wrap `owner.name` so each call records the thread it ran on."""
    real = getattr(owner, name)

    def call(*args, **kwargs):
        threads.setdefault(name, set()).add(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, call)


class TestATurnsRecallRunsOffTheEventLoop:
    """#4674: every door's recall goes through `recall_for_turn`, on the event
    loop that serves every other request. Its database reads (the switch, the
    opt-out, the scope, the facts) run in a thread. Asserts the thread each
    one ran on, not that a wrapper was called."""

    def _recall(self, monkeypatch, execution_id, names):
        threads = {}
        for owner, name in names:
            _record_threads(monkeypatch, threads, owner, name)

        async def scenario():
            return await ms.recall_for_turn(db.get_execution(execution_id), QUERY), threading.get_ident()

        lines, loop_thread = run(scenario())
        on_loop = sorted(name for name, idents in threads.items() if loop_thread in idents)
        return lines, threads, on_loop

    def test_a_recall_reads_nothing_on_the_loop(self, world, memory_on, monkeypatch):
        seed(world, OWNER_FACT)
        live = turn(world, "schedule", message=QUERY, finished=False)
        names = ((ms.db, "get_setting_value"), (ms.db, "get_memory_opt_out"),
                 (ms, "turn_scope"), (ms, "_recall_sync"))
        lines, threads, on_loop = self._recall(monkeypatch, live, names)
        assert any(OWNER_FACT in line for line in lines), lines
        assert {name for _, name in names} <= set(threads)
        assert on_loop == [], f"ran on the event loop: {on_loop}"

    def test_with_memory_off_the_switch_is_read_off_the_loop(self, world, monkeypatch):
        """The path every turn takes on a default install."""
        live = turn(world, "schedule", message=QUERY, finished=False)
        lines, threads, on_loop = self._recall(monkeypatch, live, ((ms.db, "get_setting_value"),))
        assert lines == [] and threads
        assert on_loop == [], f"ran on the event loop: {on_loop}"


# --------------------------------------------------------------------------- #
# A run started with the agent's own key and no turn named
# --------------------------------------------------------------------------- #

class TestKeyDispatchBesideARestrictedTurn:
    """The agent's key resolves to the owner. A request that names no running
    turn starts a row that carries nobody while a turn that is not the owner's
    own runs on the agent (`turn_origin_user_id`,
    abilityai/trinity-enterprise#1803), and that row uses no shared memory. A
    row that carries the owner (`_key_started`: its request named a turn of the
    owner's) uses none either beside a turn that holds the shell but may not set
    up standing work (a visitor's with `visitor_shell` on, a seated person's);
    the owner's own key work keeps it otherwise
    (`TestTheOwnersKeyWorkBesideOtherTurns`)."""

    def _key_row(self, w):
        key = db.create_agent_mcp_api_key(w.name, w.owner)
        principal = User(id=w.owner_id, username=w.owner, role="creator", email=w.owner, mcp_scope="agent",
                         agent_name=w.name, created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
        carried = tts.turn_origin_user_id(db, principal)
        ex = db.create_task_execution(w.name, QUERY, "manual", fields=TaskExecutionFields(
            source_user_id=carried, source_user_email=w.owner, source_mcp_key_id=key.id))
        return ex.id, carried

    def test_beside_a_running_visitor_turn_with_the_shell(self, world, memory_on, model, monkeypatch):
        monkeypatch.setattr(tts, "visitor_shell_allowed", lambda _db, _name: True)
        seed(world, OWNER_FACT)
        turn(world, "mcp", finished=False)                  # a visitor's turn (a keyless MCP connection), running
        ex, carried = self._key_row(world)
        assert carried is None
        row = db.get_execution(ex)
        assert ms.turn_scope(row) is None
        assert run(ms.task_memory_block(world.name, ex, QUERY)) is None
        assert memory_subject.keeps_shared_auto_memory(row, world.owner, world.owner_id) is False

    def test_beside_a_running_seated_persons_turn(self, world, memory_on, monkeypatch):
        _seat_on(monkeypatch, world)
        turn(world, "manual", user_id=world.mate_id, email=world.mate, finished=False)
        ex, _ = self._key_row(world)
        assert ms.turn_scope(db.get_execution(ex)) is None

    def test_beside_a_running_row_that_names_nobody_outside_a_visitors_door(self, world, memory_on, monkeypatch):
        """Such a row is a shared person with nobody behind it, which holds no
        shell whatever `visitor_shell` says, so the owner's key work keeps
        the agent scope beside it. A start that names no running turn is not
        the owner's."""
        monkeypatch.setattr(tts, "visitor_shell_allowed", lambda _db, _name: True)
        turn(world, "agent", agent="caller-agent", finished=False)
        unnamed, carried = self._key_row(world)
        assert carried is None
        assert ms.turn_scope(db.get_execution(unnamed)) is None
        db.update_execution_status(unnamed, "success", ExecutionResult(response="Noted."))
        row = db.get_execution(_key_started(world, "self_task"))
        assert ms.turn_scope(row) == ms.AGENT_SCOPE
        assert memory_subject.keeps_shared_auto_memory(row, world.owner, world.owner_id) is True

    def test_beside_a_seated_deciders_running_approval(self, world, memory_on, monkeypatch):
        """A seated person's approval runs as their own seated turn, which
        holds the shell."""
        _seat_on(monkeypatch, world)
        turn(world, "approved_action", user_id=world.mate_id, finished=False)
        ex, _ = self._key_row(world)
        assert ms.turn_scope(db.get_execution(ex)) is None

    def test_it_stays_out_when_it_finishes_after_that_turn_has_ended(self, world, memory_on, model, monkeypatch):
        """Decided over the row's whole run, not only at the moment memory is
        used: a row started while such a turn ran is not remembered in the
        agent scope, nor run with auto-memory, though it finishes after that
        turn has ended."""
        monkeypatch.setattr(tts, "visitor_shell_allowed", lambda _db, _name: True)
        visitor = turn(world, "mcp", finished=False)
        ex, _ = self._key_row(world)
        assert ms.turn_scope(db.get_execution(ex)) is None
        db.update_execution_status(visitor, "success", ExecutionResult(response="Done."))
        db.update_execution_status(ex, "success", ExecutionResult(response="Noted."))
        row = db.get_execution(ex)
        assert ms.turn_scope(row) is None
        assert memory_subject.keeps_shared_auto_memory(row, world.owner, world.owner_id) is False
        run(ms.retain_execution(ex))
        assert facts(world, ms.AGENT_SCOPE) == []

    def test_a_row_started_after_that_turn_ended_keeps_the_agent_scope(self, world, memory_on, model, monkeypatch):
        monkeypatch.setattr(tts, "visitor_shell_allowed", lambda _db, _name: True)
        turn(world, "mcp")                                  # a visitor's turn, already ended
        ex, _ = self._key_row(world)
        db.update_execution_status(ex, "success", ExecutionResult(response="Noted."))
        row = db.get_execution(ex)
        assert ms.turn_scope(row) == ms.AGENT_SCOPE
        assert memory_subject.keeps_shared_auto_memory(row, world.owner, world.owner_id) is True
        run(ms.retain_execution(ex))
        assert facts(world, ms.AGENT_SCOPE) == [FACT]

    def test_a_call_into_another_agent_is_judged_by_the_calling_agents_turns(self, world, memory_on):
        """The key is the calling agent's: its running turns decide, on
        whichever agent the row it started runs."""
        callee = f"{world.name}-b"
        db.register_agent_owner(callee, world.owner)
        _running_beside(world, None, "visitor with the shell")                      # on the caller
        ex = _key_started(world, "agent", on=callee)
        assert ms.turn_scope(db.get_execution(ex)) is None

    @pytest.mark.parametrize("person", ["shared person", "seated person"])
    def test_a_delegated_call_keeps_the_callees_agent_scope(self, world, memory_on, monkeypatch, person):
        """A call the calling agent makes in a person's turn names that turn
        and carries the person; where that person cannot open the callee it is
        rated `(owner, delegated)` there and keeps the callee's agent scope,
        while the person's turn is still running on the caller (a seated
        person's turn there holds the shell)."""
        callee = f"{world.name}-hub"
        db.register_agent_owner(callee, world.owner)
        assert db.can_user_access_agent(world.mate, callee) is False
        _running_beside(world, monkeypatch, person)                                   # on the caller
        key = db.create_agent_mcp_api_key(world.name, world.owner)
        ex = db.create_task_execution(callee, QUERY, "agent", fields=TaskExecutionFields(
            source_user_id=world.mate_id, source_user_email=world.mate, source_agent_name=world.name,
            source_mcp_key_id=key.id))
        assert tts.turn_actor(db, callee, ex.id)[:2] == (tts.OWNER, tts.DELEGATED)
        assert ms.turn_scope(db.get_execution(ex.id)) == ms.AGENT_SCOPE

    def test_an_unreadable_ledger_counts_as_such_a_turn(self, world, memory_on, monkeypatch):
        ex, _ = self._key_row(world)
        assert ms.turn_scope(db.get_execution(ex)) == ms.AGENT_SCOPE
        monkeypatch.setattr(db, "get_running_turn_attribution", _unreadable)
        assert ms.turn_scope(db.get_execution(ex)) is None

    def test_with_only_the_owners_turns_running_it_keeps_the_agent_scope(self, world, memory_on, model):
        seed(world, OWNER_FACT)
        turn(world, "manual", user_id=world.owner_id, email=world.owner, finished=False)
        ex, _ = self._key_row(world)
        row = db.get_execution(ex)
        assert ms.turn_scope(row) == ms.AGENT_SCOPE
        assert OWNER_FACT in (run(ms.task_memory_block(world.name, ex, QUERY)) or "")
        assert memory_subject.keeps_shared_auto_memory(row, world.owner, world.owner_id) is True


def _running_beside(w, monkeypatch, who):
    """Leave a turn of `who` running on the agent. A visitor is an anonymous
    public-link visitor; "with the shell" is the owner's `visitor_shell`
    switch, set on the agent's real guardrails."""
    if who == "nothing":
        return None
    if who == "seated person":
        _seat_on(monkeypatch, w)
    if who in ("shared person", "seated person"):
        return turn(w, "manual", user_id=w.mate_id, email=w.mate, finished=False)
    if who == "visitor with the shell":
        assert db.set_guardrails_config(w.name, {"visitor_shell": True})
    return turn(w, "public", email=f"visitor-{uuid.uuid4().hex[:6]}@example.org", finished=False)


def _key_started(w, trigger, *, on=None, schedule_id=None):
    """A row the agent's own key started, carrying the owner, as the platform
    writes it: a self-task or fan-out on the agent, a call into another agent
    (`on`), or the fire of a reminder or a loop the key set up."""
    key = db.create_agent_mcp_api_key(w.name, w.owner)
    ex = db.create_task_execution(on or w.name, QUERY, trigger, schedule_id=schedule_id, fields=TaskExecutionFields(
        source_user_id=w.owner_id, source_user_email=w.owner, source_agent_name=w.name, source_mcp_key_id=key.id))
    return ex.id


def _uses_shared_memory(agent, ex):
    """(the scope the turn reads, the scope capture writes it into, whether
    Claude Code's shared auto-memory is kept), once the row has finished."""
    from services import task_execution_service as tes
    db.update_execution_status(ex, "success", ExecutionResult(response="Noted."))
    row = db.get_execution(ex)
    return ms.turn_scope(row), (ms._prepare(ex) or {}).get("scope"), not tes.auto_memory_off_for_row(agent, row)


_KEY_WORK = {
    "self-task": {"trigger": "self_task"},
    "fan-out": {"trigger": "fan_out"},
    "call into another agent": {"trigger": "agent", "callee": True},
}


class TestTheOwnersKeyWorkBesideOtherTurns:
    """Work the agent's key starts for the owner keeps the agent's shared
    memory, except while a turn that runs shell commands but may not set up
    standing work is running on the key's agent: a visitor's turn with the
    owner's `visitor_shell` switch on, or a seated person's turn. A reminder or
    loop the key set up keeps it whenever it fires."""

    def _row(self, w, work):
        spec = _KEY_WORK[work]
        on = f"{w.name}-b" if spec.get("callee") else None
        if on:
            db.register_agent_owner(on, w.owner)
        return on or w.name, _key_started(w, spec["trigger"], on=on)

    @pytest.mark.parametrize("beside", ["nothing", "visitor", "shared person"])
    @pytest.mark.parametrize("work", list(_KEY_WORK))
    def test_on_a_default_agent_it_keeps_the_agent_scope(self, world, memory_on, monkeypatch, work, beside):
        _running_beside(world, monkeypatch, beside)
        agent, ex = self._row(world, work)
        assert _uses_shared_memory(agent, ex) == (ms.AGENT_SCOPE, ms.AGENT_SCOPE, True)

    @pytest.mark.parametrize("beside", ["visitor with the shell", "seated person"])
    @pytest.mark.parametrize("work", list(_KEY_WORK))
    def test_beside_a_turn_that_holds_the_shell_it_uses_none(self, world, memory_on, monkeypatch, work, beside):
        _running_beside(world, monkeypatch, beside)
        agent, ex = self._row(world, work)
        assert _uses_shared_memory(agent, ex) == (None, None, False)

    @pytest.mark.parametrize("beside", ["nothing", "visitor", "shared person", "visitor with the shell",
                                        "seated person"])
    @pytest.mark.parametrize("trigger, schedule_id", [("reminder", "__manual__"), ("loop", None)])
    def test_a_reminder_or_loop_the_key_set_up_keeps_it_when_it_fires(
            self, world, memory_on, model, monkeypatch, trigger, schedule_id, beside):
        """Setting one up is standing work, refused to the key while any such
        turn runs; its fires are the owner's work."""
        _running_beside(world, monkeypatch, beside)
        ex = _key_started(world, trigger, schedule_id=schedule_id)
        assert _uses_shared_memory(world.name, ex) == (ms.AGENT_SCOPE, ms.AGENT_SCOPE, True)
        run(ms.retain_execution(ex))
        assert FACT in facts(world, ms.AGENT_SCOPE)


# --------------------------------------------------------------------------- #
# The owner's own turns, on real rows (#4156's owner rows, rated for real)
# --------------------------------------------------------------------------- #

def _owner_rows(w):
    """The owner's own turns as the platform writes them, by #4156's ids."""
    own = schedule(w, w.owner)
    started = turn(w, "manual", user_id=w.owner_id, email=w.owner)
    caller = f"{w.name}-caller"
    db.register_agent_owner(caller, w.owner)
    caller_key = db.create_agent_mcp_api_key(caller, w.owner)

    def row(trigger, **fields):
        ex = db.create_task_execution(w.name, QUERY, trigger, schedule_id=fields.pop("schedule_id", None),
                                      fields=TaskExecutionFields(**fields))
        return ex.id

    return {
        "owner-in-workspace": row("public", source_user_email=w.owner, source_channel="portal"),
        "owner-public-link-door-matched": row("public", source_user_email=w.owner,
                                              source_matched_user_id=w.owner_id),
        "owner-telegram-door-matched": row("telegram", source_user_email=w.owner, source_channel="telegram",
                                           source_channel_client=w.owner, source_matched_user_id=w.owner_id),
        "owner-chat-case": row("chat", source_user_id=w.owner_id, source_user_email=w.owner.upper()),
        "task-owner": row("manual", source_user_id=w.owner_id, source_user_email=w.owner),
        "owner-session": row("session", source_user_id=w.owner_id, source_user_email=w.owner),
        "owner-a2a": row("a2a", source_user_id=w.owner_id, source_user_email=w.owner),
        "operator-response": row("operator_response", continues_execution_id=started),
        "caller-wake": row("caller_wake", continues_execution_id=started),
        "agent-to-agent": row("agent", source_user_id=w.owner_id, source_user_email=w.owner,
                              source_agent_name=caller, source_mcp_key_id=caller_key.id),
        "headless-schedule": row("schedule", schedule_id=own),
        "seat-run-for-owner": _addressed(w, own, w.owner),
    }


def _owner_keeps_it(agent, ex):
    """The owner's turn keeps the agent's shared memory: the rating line,
    auto-memory on every wire, and the agent scope wherever retrieval names one."""
    from services import task_execution_service as tes
    row = db.get_execution(ex)
    assert memory_subject.shared_memory_turn(row).allowed is True
    assert memory_subject.keeps_shared_auto_memory(row, ms.owner_email(agent), ms.owner_id(agent)) is True
    assert tes.auto_memory_off_for_row(agent, row) is False
    assert tes.auto_memory_off_for_row(agent, vars(row)) is False
    if memory_subject.resolve(row).kind != memory_subject.SKIP:
        assert ms.turn_scope(row) == ms.AGENT_SCOPE
        return True
    return False


class TestTheOwnersOwnTurnsOnRealRows:
    """#4156 pins its owner rows over stand-ins with the rating line held
    open; here the same turns are real rows, rated for real, on a default
    agent, quiet and beside each other kind of running turn."""

    @pytest.mark.parametrize("beside", ["nothing", "visitor", "shared person", "visitor with the shell"])
    def test_every_owner_turn_keeps_the_agents_shared_memory(self, world, monkeypatch, beside):
        rows = _owner_rows(world)
        _running_beside(world, monkeypatch, beside)
        scoped = [label for label, ex in rows.items() if _owner_keeps_it(world.name, ex)]
        assert {"owner-in-workspace", "owner-chat-case", "task-owner", "agent-to-agent",
                "headless-schedule", "seat-run-for-owner"} <= set(scoped)

    @pytest.mark.parametrize("beside", ["nothing", "visitor", "shared person"])
    def test_an_owner_with_no_email_address_keeps_it_by_id(self, monkeypatch, beside):
        s = uuid.uuid4().hex[:8]
        admin, mate = f"adm{s}", f"mate-{s}@example.com"
        db.create_user(UserCreate(username=admin, role="admin", password="x"))
        db.create_user(UserCreate(username=mate, email=mate, role="creator", password="x"))
        name = f"tier-mem-noaddr-{s}"
        db.register_agent_owner(name, admin)
        db.share_agent(name, admin, mate)
        w = SimpleNamespace(name=name, owner=admin, mate=mate, owner_id=_uid(admin), mate_id=_uid(mate))
        _running_beside(w, monkeypatch, beside)
        started = turn(w, "manual", user_id=w.owner_id, email=admin)
        for trigger in ("chat", "manual", "session", "a2a"):
            ex = turn(w, trigger, user_id=w.owner_id, email=admin, finished=False)
            _owner_keeps_it(name, ex)
        _owner_keeps_it(name, db.create_task_execution(
            name, QUERY, "operator_response", fields=TaskExecutionFields(continues_execution_id=started)).id)
        _owner_keeps_it(name, turn(w, "schedule", schedule_id=schedule(w, admin), finished=False))


# --------------------------------------------------------------------------- #
# A workflow step, an approval and a voice turn
# --------------------------------------------------------------------------- #

def _shared_memory(w, ex):
    """(the line's answer, the scope the turn reads and writes, auto-memory kept)."""
    row = db.get_execution(ex)
    return (memory_subject.shared_memory_turn(row).allowed, ms.turn_scope(row),
            memory_subject.keeps_shared_auto_memory(row, w.owner, w.owner_id))


def _listed_as_headless(monkeypatch, trigger):
    """The whose-memory table and the auto-memory rules widened to `trigger`,
    so the rating line alone decides."""
    monkeypatch.setattr(memory_subject, "AGENT_SCOPE_TRIGGERS", memory_subject.AGENT_SCOPE_TRIGGERS | {trigger})
    monkeypatch.setattr(memory_subject, "_AUTO_MEMORY_HEADLESS_TRIGGERS",
                        memory_subject._AUTO_MEMORY_HEADLESS_TRIGGERS | {trigger})
    monkeypatch.setattr(memory_subject, "_AUTO_MEMORY_NEVER_TRIGGERS",
                        memory_subject._AUTO_MEMORY_NEVER_TRIGGERS - {trigger})


class TestTurnsTheWhoseMemoryTableDoesNotList:
    """A workflow step (`run_step`), an approved action and a voice turn are
    not on the whose-memory table, so none of them uses the agent's shared
    memory. The rating line answers for each as well, so listing one later
    cannot open the agent scope to a turn rated below the owner."""

    @pytest.fixture
    def step_provider(self, monkeypatch):
        answer = {"confirmed": False}
        monkeypatch.setattr(tts, "_run_step_provider", lambda _db, _agent, _ex: answer["confirmed"])
        return answer

    def test_a_workflow_step_uses_no_shared_memory(self, world, memory_on, step_provider):
        ex = turn(world, tts.RUN_STEP_TRIGGER)
        assert tts.turn_actor(db, world.name, ex) == (tts.SHARE, tts.PERSON, None)
        assert _shared_memory(world, ex) == (False, None, False)
        step_provider["confirmed"] = True
        assert tts.turn_actor(db, world.name, ex) == (tts.OWNER, None, None)
        assert _shared_memory(world, ex) == (True, None, False)

    def test_listed_a_step_the_provider_confirms_uses_it_and_any_other_step_does_not(
            self, world, memory_on, monkeypatch, step_provider):
        _listed_as_headless(monkeypatch, tts.RUN_STEP_TRIGGER)
        ex = turn(world, tts.RUN_STEP_TRIGGER)
        assert _shared_memory(world, ex) == (False, None, False)
        step_provider["confirmed"] = True
        assert _shared_memory(world, ex) == (True, ms.AGENT_SCOPE, True)

    def test_an_approved_action_uses_no_shared_memory(self, world, memory_on, monkeypatch):
        owners = turn(world, "approved_action", user_id=world.owner_id)
        assert tts.turn_actor(db, world.name, owners) == (tts.OWNER, None, None)
        assert _shared_memory(world, owners) == (True, None, False)
        _seat_on(monkeypatch, world)
        seated = turn(world, "approved_action", user_id=world.mate_id)
        assert tts.turn_actor(db, world.name, seated) == (tts.OWNER, tts.SEAT, world.mate_id)
        assert _shared_memory(world, seated) == (False, None, False)

    def test_listed_a_seated_deciders_approved_action_uses_only_their_own_scope(
            self, world, memory_on, monkeypatch):
        _listed_as_headless(monkeypatch, "approved_action")
        _seat_on(monkeypatch, world)
        seated = turn(world, "approved_action", user_id=world.mate_id)
        assert _shared_memory(world, seated) == (False, world.mate, False)       # their own scope
        assert _shared_memory(world, turn(world, "approved_action", user_id=world.owner_id)) == \
            (True, ms.AGENT_SCOPE, True)

    def test_a_voice_turn_uses_no_shared_memory(self, world, memory_on, monkeypatch):
        owners = turn(world, "voice", user_id=world.owner_id, email=world.owner)
        assert _shared_memory(world, owners) == (True, None, False)
        nobody = turn(world, "voice")
        assert tts.turn_actor(db, world.name, nobody) == (tts.SHARE, tts.PERSON, None)
        assert _shared_memory(world, nobody) == (False, None, False)
        _listed_as_headless(monkeypatch, "voice")
        assert _shared_memory(world, nobody) == (False, None, False)
        assert _shared_memory(world, owners)[:2] == (True, ms.AGENT_SCOPE)


# --------------------------------------------------------------------------- #
# No reader of the memory store outside the reviewed set
# --------------------------------------------------------------------------- #

_SRC = __import__("pathlib").Path(__file__).resolve().parents[2] / "src"
_BACKEND = _SRC / "backend"
_STORE_TABLES = ("agent_memory_facts", "agent_memory_fact_events")
_MEMORY_SERVICE = "memory_service"
# `memory_service` functions that read a scope's facts by the scope or address
# their caller names, never by turn. `recall_for_turn` is the turn's reader.
_BY_SCOPE = frozenset({"recall", "recall_records", "search_records", "_recall_sync", "_scope_matrix"})
# The store's own home: its methods, its table definitions and its DDL.
_STORE_HOME = ("db/memory_facts.py", "db/tables.py", "db/schema.py", "db/migrations.py")

_OWNER_DOOR = "the owner's door (a person, signed in, owner-gated)"
_CAPTURE = "capture: the scope `_prepare` chose with `turn_scope`"
_COUNT = "a count, no fact text"
# Every place outside the store's home that names the store, and why it may.
# Keyed (file, function, the name it uses); a new one fails the guard below.
_REVIEWED = {
    ("services/memory_service.py", "recall_for_turn", "_recall_sync"): "the turn's reader: `turn_scope(turn)`",
    ("services/memory_service.py", "task_memory_block", "recall"): "the agent scope, once `turn_scope` names it",
    ("services/memory_service.py", "recall", "recall_records"): "renders `recall_records`; callers reviewed here",
    ("services/memory_service.py", "recall_records", "_recall_sync"): "by scope; its callers are reviewed here",
    ("services/memory_service.py", "search_records", "_recall_sync"): "by scope; its callers are reviewed here",
    ("services/memory_service.py", "_recall_sync", "_scope_matrix"): "the read under every reader above",
    ("services/memory_service.py", "_recall_sync", "mark_memory_facts_recalled"): "the read's own bookkeeping",
    ("services/memory_service.py", "_recall_sync", "insert_memory_fact_events"): "the read's own journal row",
    ("services/memory_service.py", "_recall_sync", "recall"): "the journal's op name",
    ("services/memory_service.py", "_scope_matrix", "list_memory_facts"): "the read under every reader above",
    ("services/memory_service.py", "_scope_matrix", "memory_scope_fingerprint"): "its cache key",
    ("services/memory_service.py", "_retain_execution", "_scope_matrix"): _CAPTURE + " (reconcile neighbours)",
    ("services/memory_service.py", "_apply", "insert_memory_fact"): _CAPTURE,
    ("services/memory_service.py", "_apply", "update_memory_fact_text"): _CAPTURE,
    ("services/memory_service.py", "_apply", "soft_delete_memory_fact"): _CAPTURE,
    ("services/memory_service.py", "_apply", "prune_memory_scope"): _CAPTURE,
    ("services/memory_service.py", "_apply", "insert_memory_fact_events"): _CAPTURE,
    ("services/memory_service.py", "_apply", "prune_memory_fact_events"): _CAPTURE + " (journal retention)",
    ("services/memory_service.py", "_journal_screened", "insert_memory_fact_events"): _CAPTURE,
    ("services/memory_service.py", "_budget_exceeded", "count_memory_retains_since"): _COUNT,
    ("services/memory_service.py", "status", "memory_fact_stats"): _COUNT,
    ("routers/agent_memory.py", "_agent_status", "memory_fact_stats"): _COUNT,
    ("routers/agent_memory.py", "list_retrieval_memory_facts_endpoint", "list_memory_facts"): _OWNER_DOOR,
    ("routers/agent_memory.py", "search_retrieval_memory_endpoint", "search_records"): _OWNER_DOOR,
    ("routers/agent_memory.py", "list_retrieval_memory_events_endpoint", "list_memory_fact_events"): _OWNER_DOOR,
    ("routers/agent_memory.py", "forget_retrieval_memory_fact_endpoint", "soft_delete_memory_fact"): _OWNER_DOOR,
    ("routers/agent_memory.py", "forget_retrieval_memory_fact_endpoint", "insert_memory_fact_events"): _OWNER_DOOR,
    ("routers/agent_memory.py", "search_retrieval_memory_agent_endpoint", "search_records"):
        "the agent's door: the scope is `turn_scope` of its running turn",
    ("services/person_memory_service.py", "_facts_in_scope", "list_memory_facts"): _COUNT + " (owner's person view)",
    ("db/public_links.py", "<module>", "agent_memory_facts"): "the table import for the line below",
    ("db/public_links.py", "PublicLinkOperations.list_user_memory_people", "agent_memory_facts"):
        _COUNT + " (owner's person view)",
    ("db/agent_cleanup.py", "<module>", "agent_memory_facts"): "deleted with the agent",
    ("db/agent_cleanup.py", "<module>", "agent_memory_fact_events"): "deleted with the agent",
    ("services/skill_gate_service.py", "_skill_descriptions", "recall"): "`agent_skills_listing.recall`, not memory",
}


def _store_methods():
    """Every public method of the store's DB class, read from its source, so
    a method added there is covered without touching this file."""
    import ast
    tree = ast.parse((_BACKEND / "db" / "memory_facts.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "MemoryFactOperations":
            return frozenset(f.name for f in node.body
                             if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and not f.name.startswith("_"))
    raise AssertionError("MemoryFactOperations not found")


def _store_references(rel, source, methods=None):
    """`(file, function, name)` for every place `source` names the store: a
    store method under any owner, a by-scope reader of `memory_service` (by
    attribute under any owner, by import, by name inside the module, by
    string, or through `getattr` on the module with a computed name), the
    module imported by a string, and the two tables (by name or in any string,
    raw SQL included). Docstrings are not code and are skipped."""
    import ast
    methods = methods if methods is not None else _store_methods()
    tree = ast.parse(source)
    inside = rel == f"services/{_MEMORY_SERVICE}.py"
    modules = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
               for a in n.names if a.name.split(".")[-1] == _MEMORY_SERVICE}
    bodies = [n.body for n in ast.walk(tree) if isinstance(getattr(n, "body", None), list)]
    docstrings = {id(stmt.value) for body in bodies for stmt in body
                  if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)}
    found = set()

    def dotted(node):
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else None

    def named(text):
        if text in methods or text in _BY_SCOPE:
            return text
        return next((t for t in _STORE_TABLES if t in text), None)

    def visit(node, where):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            where = node.name if where == "<module>" else f"{where}.{node.name}"
        hit = None
        if isinstance(node, ast.Attribute) and (node.attr in methods or node.attr in _BY_SCOPE
                                                or node.attr in _STORE_TABLES):
            hit = node.attr
        elif isinstance(node, ast.Name) and (node.id in methods or node.id in _STORE_TABLES
                                             or (inside and node.id in _BY_SCOPE)):
            hit = node.id
        elif isinstance(node, ast.ImportFrom):
            from_service = (node.module or "").split(".")[-1] == _MEMORY_SERVICE
            for a in node.names:
                if a.name in methods or a.name in _STORE_TABLES or (from_service and a.name in _BY_SCOPE | {"*"}):
                    found.add((rel, where, a.name))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            hit = named(node.value) or (node.value if not inside and node.value.split(".")[-1] == _MEMORY_SERVICE
                                        else None)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr"
              and node.args and dotted(node.args[0]) in modules
              and not (len(node.args) > 1 and isinstance(node.args[1], ast.Constant))):
            hit = "getattr"
        if hit is not None:
            found.add((rel, where, hit))
        for child in ast.iter_child_nodes(node):
            visit(child, where)

    visit(tree, "<module>")
    return found


def _is_the_facade(reference):
    """`database.py`'s one-line delegation of each store method."""
    rel, where, name = reference
    return rel == "database.py" and where == f"DatabaseManager.{name}"


def _scanned_sources():
    for base, prefix in ((_BACKEND, ""), (_SRC / "scheduler", "scheduler/")):
        for path in sorted(base.rglob("*.py")):
            rel = prefix + path.relative_to(base).as_posix()
            if rel.startswith(("enterprise/", "tests/", "migrations/versions/")) or rel in _STORE_HOME:
                continue
            yield rel, path.read_text()


def _store_references_in_the_tree():
    methods = _store_methods()
    found = set()
    for rel, source in _scanned_sources():
        found |= _store_references(rel, source, methods)
    return {r for r in found if not _is_the_facade(r)}


def test_every_reader_of_the_store_reads_through_the_turn():
    """A prompt reader asks `memory_service.recall_for_turn`, which reads the
    scope `turn_scope` gives the turn, the same answer capture uses. Every
    other place that names the store (`src/backend` outside the private
    submodule, and `src/scheduler`) is in the reviewed set, and the set holds
    no entry the code no longer has."""
    found = _store_references_in_the_tree()
    assert found - set(_REVIEWED) == set()
    assert set(_REVIEWED) - found == set()


# Each way new code can name the store; the guard must see every one.
_NEW_CODE = {
    "a plain call": ("services/new_reader.py", """
from services import memory_service
async def read(agent, email, query):
    return await memory_service.recall(agent, email, query)
"""),
    "the module path": ("services/new_reader.py", """
import services.memory_service
async def read(agent, email, query):
    return await services.memory_service.recall(agent, email, query)
"""),
    "an aliased import": ("services/new_reader.py", """
from services import memory_service as mem
async def read(agent, email, query):
    return await mem.recall(agent, email, query)
"""),
    "an aliased module path": ("services/new_reader.py", """
import services.memory_service as mem
async def read(agent, email, query):
    return await mem.recall_records(agent, email, query)
"""),
    "a name looked up at run time": ("services/new_reader.py", """
from services import memory_service
async def read(agent, email, query, which):
    return await getattr(memory_service, which)(agent, email, query)
"""),
    "getattr with the reader's name": ("services/new_reader.py", """
from services import memory_service
async def read(agent, email, query):
    return await getattr(memory_service, "recall")(agent, email, query)
"""),
    "a from-import of a reader": ("services/new_reader.py", """
from services.memory_service import recall as remember
async def read(agent, email, query):
    return await remember(agent, email, query)
"""),
    "the module imported by its name": ("services/new_reader.py", """
import importlib
def read():
    return importlib.import_module("services.memory_service")
"""),
    "a new wrapper inside memory_service": ("services/memory_service.py", """
async def recall_for_address(agent, email, query):
    return await recall(agent, email, query)
"""),
    "the history log": ("services/new_reader.py", """
from database import db
def read(agent):
    return [e.get("candidate_text") for e in db.list_memory_fact_events(agent)]
"""),
    "a store method under another name": ("services/new_reader.py", """
def read(store, agent, email):
    return store.list_memory_facts(agent, email)
"""),
    "the facts table object": ("db/new_reader.py", """
from sqlalchemy import select
from db.tables import agent_memory_facts
def read(conn):
    return conn.execute(select(agent_memory_facts.c.text)).all()
"""),
    "raw SQL on the facts table": ("db/new_reader.py", """
from sqlalchemy import text
def read(conn):
    return conn.execute(text("SELECT text FROM agent_memory_facts")).all()
"""),
    "raw SQL on the history log": ("db/new_reader.py", """
from sqlalchemy import text
def read(conn):
    return conn.execute(text("SELECT candidate_text FROM agent_memory_fact_events")).all()
"""),
}


def test_the_guard_reads_the_backend_and_the_scheduler():
    """Both trees that can reach the database are walked, and the store's own
    home is the only part left out."""
    scanned = {rel for rel, _source in _scanned_sources()}
    assert {"services/memory_service.py", "routers/agent_memory.py", "scheduler/service.py"} <= scanned
    assert not scanned & set(_STORE_HOME)


@pytest.mark.parametrize("shape", list(_NEW_CODE))
def test_the_guard_sees_each_way_of_naming_the_store(shape):
    rel, source = _NEW_CODE[shape]
    assert _store_references(rel, source) - set(_REVIEWED), shape
