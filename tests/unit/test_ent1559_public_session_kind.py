"""A public chat session is looked up by its identifier and its kind
(abilityai/trinity-enterprise#1559).

``public_chat_sessions`` holds one row per ``(link_id, session_identifier)`` and
records what the identifier is in ``identifier_type``: ``email`` (a verified
visitor, keyed by the lowercased address), ``anonymous`` (keyed by an id the
browser keeps) or a channel name (keyed by the adapter, under the agent name).
The lookups behind ``GET /api/public/history/{token}``,
``POST /api/public/chat/{token}`` and ``DELETE /api/public/session/{token}``
matched on the link and the identifier only.

Now each of them names the kind it is looking for:

* the anonymous branch resolves only ``anonymous`` rows and the email branch only
  ``email`` rows, on history, chat and clear;
* an anonymous id is 1-128 characters of the alphabet the server mints from
  (``A-Z a-z 0-9 _ -``); any other id is answered exactly as an id nobody holds:
  an empty history, a fresh session under a server-minted id, nothing cleared;
* a create that finds its key held by another kind never returns that row: the
  anonymous branch starts a session under a fresh id, and the email branch
  retires an ``anonymous`` row under the address (kind ``retired``, re-keyed
  ``retired:<its row id>``, messages kept) and creates its own;
* uploads go into a folder named after the session row, not the identifier;
* channel callers get the row they got before.

Driven through the real route functions and the real ``run_public_chat`` over a
real database (db_harness, #300 — SQLite always, PostgreSQL when
TEST_POSTGRES_URL is set). The cases that turn on how a failed insert, a
savepoint and two concurrent transactions behave carry ``requires_postgres``,
so CI's PostgreSQL tier runs them on the real server. Stubbed: the container check, the dispatch, the
caller prompt, the client IP, the rate limit and the link resolution.

Related flow: docs/memory/feature-flows/public-agent-links.md
"""
from __future__ import annotations

import asyncio
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db_harness import db_backend, seed_agent, seed_user  # noqa: E402,F401

pytestmark = pytest.mark.unit

AGENT = "kind-1559"
IP = "203.0.113.9"
VISITOR = "visitor@example.com"
REPLY = "Here is the answer."
# The address as stored, and as a browser might send it back.
SENT = [VISITOR, "Visitor@Example.COM"]
# An id of the alphabet the server mints from, lowercase so an `email` row can hold it.
PLAIN_ID = "zk3qwerty9abcdefghijkl"
HELD_ROW = "held-row-1559"


# ---------------------------------------------------------------------------
# The real routes and the real service over a real database
# ---------------------------------------------------------------------------

@pytest.fixture
def world(db_backend, monkeypatch):
    # Imported here: the unit conftest pops service modules before every test.
    import services.skill_gate_service as gate
    import services.task_execution_service as tes
    from database import db
    from routers import public as router
    from services import public_chat_service as pcs

    seed_user(1, "owner-1559")
    seed_agent(AGENT, 1)
    link = db.create_public_link(AGENT, "owner-1559", name="Kind")
    link = link if isinstance(link, dict) else link.model_dump()

    prompts: list = []
    spawned: list = []

    async def _dispatch(**kw):
        prompts.append(kw["message"])
        return SimpleNamespace(status="success", response=REPLY, cost=0.0, error=None,
                               execution_id=kw.get("execution_id") or "ex-1559")

    async def _no_recall(*a, **k):
        return []

    def _background(**kw):
        spawned.append(kw)

        async def _nothing():
            return None
        return _nothing()

    monkeypatch.setattr(tes, "dispatch_and_await_terminal", _dispatch)
    monkeypatch.setattr(pcs, "get_agent_container", lambda name: SimpleNamespace(status="running"))
    monkeypatch.setattr(pcs, "build_public_channel_caller_prompt", lambda *a, **k: None)
    monkeypatch.setattr(pcs, "_execute_public_chat_background", _background)
    monkeypatch.setattr(pcs.memory_service, "recall_for_turn", _no_recall)
    monkeypatch.setattr(gate, "gate_hold_on_write", lambda agent, text: {})
    monkeypatch.setattr(router, "_get_client_ip", lambda request: IP)
    monkeypatch.setattr(router, "check_public_link_rate_limit", lambda ip: None)
    monkeypatch.setattr(router, "_validate_public_link", lambda token: link)

    def chat(text, *, session_id=None, session_token=None, async_mode=False, files=None):
        """One turn. Returns the `session_id` the answer carries."""
        request = SimpleNamespace(message=text, session_id=session_id, session_token=session_token,
                                  async_mode=async_mode, files=files)
        out = asyncio.run(pcs.run_public_chat(link, request, IP))
        return out["session_id"] if isinstance(out, dict) else out.session_id

    def history(*, session_id=None, session_token=None):
        return asyncio.run(router.get_public_chat_history(
            "tok", None, session_token=session_token, session_id=session_id))

    def shown(**who):
        return [m["content"] for m in history(**who).messages]

    def clear(*, session_id=None, session_token=None):
        return asyncio.run(router.clear_public_session(
            "tok", None, session_token=session_token, session_id=session_id))

    def sessions():
        """Every session row, read past the lookups under test."""
        from db.engine import get_engine
        from sqlalchemy import text

        with get_engine().connect() as conn:
            return [dict(r._mapping) for r in conn.execute(text(
                "SELECT id, link_id, session_identifier, identifier_type, message_count "
                "FROM public_chat_sessions ORDER BY created_at, id"))]

    def session(kind, identifier):
        found = [r for r in sessions() if r["link_id"] == link["id"]
                 and r["identifier_type"] == kind and r["session_identifier"] == identifier]
        assert len(found) <= 1
        return found[0] if found else None

    def contents(session_row_id):
        return [m.content for m in db.get_recent_public_chat_messages(
            session_row_id, limit=100, include_held=True)]

    def require_email(on: bool):
        assert db.set_access_policy(AGENT, on, True) is True
        assert bool(db.get_access_policy(AGENT)["require_email"]) is on

    def verify(email):
        code = db.create_verification(link["id"], email)["code"]
        ok, _reason, issued = db.verify_code(link["id"], email, code)
        assert ok
        return issued["session_token"]

    return SimpleNamespace(
        db=db, pcs=pcs, link=link, prompts=prompts, spawned=spawned, chat=chat, history=history,
        shown=shown, clear=clear, sessions=sessions, session=session, contents=contents,
        require_email=require_email, verify=verify)


@pytest.fixture
def visitor(world):
    """A verified visitor has chatted; then the owner turns the email requirement off."""
    world.require_email(True)
    token = world.verify(VISITOR)
    world.chat("my question", session_token=token)
    row = world.session("email", VISITOR)
    assert row is not None, "the setup must leave an `email` row to look for"
    assert world.contents(row["id"]) == ["my question", REPLY]
    world.require_email(False)
    return SimpleNamespace(token=token, row_id=row["id"])


def _in_use_error(db):
    """The class the facade's own db module raises. Read from the function's
    globals, not from `sys.modules`: other suites re-import `db.public_chat`,
    and the copy they leave there is not the one the facade holds."""
    return type(db._public_chat_ops).get_or_create_session.__globals__["SessionIdentifierInUseError"]


@contextmanager
def _row_committed_before_the_insert(link_id, identifier, kind):
    """The window between a create's select and its insert: another connection
    commits a row of `kind` under the same key just before the first session
    insert on this engine runs. One-shot: its own insert fires the hook again."""
    from db.engine import get_engine
    from sqlalchemy import event, text

    engine = get_engine()
    done: list = []

    def _hook(conn, cursor, statement, parameters, context, executemany):
        if done or "INSERT INTO public_chat_sessions" not in statement:
            return
        done.append(True)
        with engine.begin() as other:
            other.execute(text(
                "INSERT INTO public_chat_sessions (id, link_id, session_identifier, identifier_type, "
                "created_at, last_message_at, message_count, total_cost) "
                "VALUES (:id, :link, :ident, :kind, :now, :now, 0, 0.0)"),
                {"id": HELD_ROW, "link": link_id, "ident": identifier, "kind": kind,
                 "now": "2026-01-01T00:00:00Z"})

    event.listen(engine, "before_cursor_execute", _hook)
    try:
        yield done
    finally:
        event.remove(engine, "before_cursor_execute", _hook)


# ---------------------------------------------------------------------------
# The anonymous branch resolves only `anonymous` rows — all three routes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("sent", SENT)
def test_history_for_an_anonymous_id_shows_nothing_of_an_email_session(world, visitor, sent):
    out = world.history(session_id=sent)

    assert out.messages == [] and out.message_count == 0
    assert out.session_id == sent


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("sent", SENT)
def test_chat_with_an_anonymous_id_starts_its_own_session(world, visitor, sent, async_mode):
    returned = world.chat("another question", session_id=sent, async_mode=async_mode)

    assert world.contents(visitor.row_id) == ["my question", REPLY]
    assert returned and returned != sent and returned.lower() != VISITOR
    own = world.session("anonymous", returned)
    assert own is not None and own["id"] != visitor.row_id
    assert world.contents(own["id"])[0] == "another question"
    if async_mode:
        # The background turn is handed the session that exists.
        assert world.spawned[-1]["chat_session_id"] == own["id"]
        assert world.spawned[-1]["session_identifier"] == returned
    else:
        # The id the answer carries is the one that continues the conversation.
        assert world.chat("and one more", session_id=returned) == returned
        assert world.contents(own["id"]) == ["another question", REPLY, "and one more", REPLY]


@pytest.mark.parametrize("sent", SENT)
def test_clear_for_an_anonymous_id_leaves_an_email_session_in_place(world, visitor, sent):
    out = world.clear(session_id=sent)

    assert out.cleared is True and out.new_session_id
    kept = world.session("email", VISITOR)
    assert kept is not None and kept["id"] == visitor.row_id
    assert world.contents(visitor.row_id) == ["my question", REPLY]


def test_an_id_held_by_another_kind_is_answered_as_an_id_nobody_holds(world, visitor):
    held, free = VISITOR, "nobody@example.com"

    for sent in (held, free):
        out = world.history(session_id=sent)
        assert (out.messages, out.message_count, out.session_id) == ([], 0, sent)

        returned = world.chat("hello", session_id=sent)
        assert returned != sent
        assert world.session("anonymous", sent) is None

        cleared = world.clear(session_id=sent)
        assert cleared.cleared is True and cleared.new_session_id not in ("", None, sent)

    assert world.contents(visitor.row_id) == ["my question", REPLY]


# ---------------------------------------------------------------------------
# Which ids the anonymous branch takes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "sent",
    ["someone@example.com", "T0123:U0456:C0789", "has space", "a\x00b", "x" * 129],
    ids=["address", "channel-key", "space", "nul", "too-long"],
)
def test_an_anonymous_id_outside_the_minted_alphabet_is_not_adopted(world, sent):
    returned = world.chat("hello", session_id=sent)

    assert returned != sent
    assert [r["session_identifier"] for r in world.sessions()] == [returned]
    assert world.shown(session_id=sent) == []
    assert world.shown(session_id=returned) == ["hello", REPLY]


@pytest.mark.parametrize("sent", ["someone@example.com", "T0123:U0456:C0789"], ids=["address", "channel-key"])
def test_an_anonymous_row_stored_under_an_id_of_another_shape_is_no_longer_addressed(world, sent):
    """A row written before the shape rule: the anonymous branch does not reach it."""
    stored = world.db.get_or_create_public_chat_session(world.link["id"], sent, "anonymous")
    world.db.add_public_chat_message(stored.id, "user", "an earlier question")

    assert world.shown(session_id=sent) == []
    assert world.clear(session_id=sent).cleared is True
    assert world.chat("hello", session_id=sent) != sent
    assert world.contents(stored.id) == ["an earlier question"]


@pytest.mark.parametrize(
    "sent",
    ["Zk3-QwErTy_9aBcDeFgHiJ", "3f2b8c1e-9d4a-4e6f-8a1b-2c3d4e5f6a7b", "x" * 128],
    ids=["minted", "uuid", "longest"],
)
def test_an_anonymous_id_of_the_minted_alphabet_is_kept(world, sent):
    assert world.chat("hello", session_id=sent) == sent
    assert world.session("anonymous", sent) is not None
    assert world.shown(session_id=sent) == ["hello", REPLY]


def test_a_reload_and_a_new_conversation_on_an_open_link(world):
    first = world.chat("hello")
    assert re.fullmatch(r"[A-Za-z0-9_-]{22}", first)

    assert world.shown(session_id=first) == ["hello", REPLY]            # a reload
    assert world.chat("again", session_id=first) == first
    assert world.shown(session_id=first) == ["hello", REPLY, "again", REPLY]

    out = world.clear(session_id=first)                                  # "new conversation"
    assert out.cleared is True and out.new_session_id not in ("", None, first)
    assert world.shown(session_id=first) == []
    assert world.chat("fresh", session_id=out.new_session_id) == out.new_session_id
    assert world.shown(session_id=out.new_session_id) == ["fresh", REPLY]


# ---------------------------------------------------------------------------
# A create whose key another kind holds
# ---------------------------------------------------------------------------

@pytest.mark.requires_postgres
def test_a_create_that_loses_its_key_to_another_kind_is_refused(world):
    with _row_committed_before_the_insert(world.link["id"], PLAIN_ID, "email") as done:
        with pytest.raises(Exception) as refused:
            world.db.get_or_create_public_chat_session(world.link["id"], PLAIN_ID, "anonymous")

    assert done, "the window between the select and the insert was not exercised"
    assert type(refused.value).__name__ == "SessionIdentifierInUseError"
    assert PLAIN_ID not in str(refused.value)
    assert [(r["id"], r["identifier_type"]) for r in world.sessions()] == [(HELD_ROW, "email")]


@pytest.mark.requires_postgres
@pytest.mark.parametrize("async_mode", [False, True])
def test_a_turn_that_loses_its_key_to_another_kind_gets_its_own_session(world, async_mode):
    with _row_committed_before_the_insert(world.link["id"], PLAIN_ID, "email") as done:
        returned = world.chat("hello", session_id=PLAIN_ID, async_mode=async_mode)

    assert done, "the window between the select and the insert was not exercised"
    assert returned != PLAIN_ID
    assert world.contents(HELD_ROW) == []
    own = world.session("anonymous", returned)
    assert own is not None and world.contents(own["id"])[0] == "hello"
    if async_mode:
        assert world.spawned[-1]["chat_session_id"] == own["id"]
        assert world.spawned[-1]["session_identifier"] == returned
    else:
        assert world.chat("again", session_id=returned) == returned
        assert world.contents(own["id"]) == ["hello", REPLY, "again", REPLY]


# ---------------------------------------------------------------------------
# The email branch resolves only `email` rows
# ---------------------------------------------------------------------------

@pytest.mark.requires_postgres
def test_a_verified_visitor_does_not_continue_a_session_of_another_kind(world):
    db = world.db
    earlier = db.get_or_create_public_chat_session(world.link["id"], VISITOR, "anonymous")
    db.add_public_chat_message(earlier.id, "user", "an earlier question")
    db.add_public_chat_message(earlier.id, "assistant", "an earlier answer")
    kept = ["an earlier question", "an earlier answer"]

    world.require_email(True)
    token = world.verify(VISITOR)
    assert world.shown(session_token=token) == []

    world.chat("my first question", session_token=token)

    assert "an earlier" not in world.prompts[-1]
    assert world.shown(session_token=token) == ["my first question", REPLY]
    own = world.session("email", VISITOR)
    assert own is not None and own["id"] != earlier.id
    # The earlier row is kept, under a key and a kind no lookup asks for.
    retired_key = f"retired:{earlier.id}"
    assert world.session("retired", retired_key)["id"] == earlier.id
    assert world.contents(earlier.id) == kept

    # Neither branch reaches it afterwards.
    assert world.clear(session_token=token).cleared is True
    assert world.session("email", VISITOR) is None
    assert world.contents(earlier.id) == kept
    world.require_email(False)
    for sent in (VISITOR, retired_key):
        assert world.shown(session_id=sent) == []
        assert world.chat("hello", session_id=sent) != sent
        world.clear(session_id=sent)
    assert world.contents(earlier.id) == kept
    assert world.session("retired", retired_key)["id"] == earlier.id


# ---------------------------------------------------------------------------
# Uploads
# ---------------------------------------------------------------------------

def test_each_session_uploads_into_its_own_folder(world, monkeypatch):
    seen: list = []

    async def _uploads(**kw):
        seen.append(kw["session_id"])
        return [], None, False, []

    monkeypatch.setattr(world.pcs, "process_file_uploads", _uploads)
    monkeypatch.setattr(world.pcs, "decode_web_file", lambda f: b"x")
    attachment = SimpleNamespace(name="notes.txt", mimetype="text/plain", size=1, dict=lambda: {})

    world.require_email(True)
    token = world.verify(VISITOR)
    world.chat("see attached", session_token=token, files=[attachment])
    world.require_email(False)
    returned = world.chat("see attached", session_id="visitor_example_com", files=[attachment])

    def folder(session_id):
        # upload_service.process_file_uploads names the folder this way.
        return re.sub(r"[^a-zA-Z0-9_-]", "_", session_id)

    assert folder(seen[0]) != folder(seen[1])
    assert seen[0] == world.session("email", VISITOR)["id"]
    assert seen[1] == world.session("anonymous", returned)["id"]


# ---------------------------------------------------------------------------
# Channel callers — same table, keyed by agent name: unchanged
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kind,identifier", [
    ("slack", "T0123:U0456:D0789"),
    ("telegram", "8123456:4455:4455"),
    ("whatsapp", "bind-1:whatsapp:+15550100"),
])
def test_a_channel_caller_gets_the_session_it_got_before(world, kind, identifier):
    db = world.db
    # The same string under a public link, in a kind a link holds.
    on_the_link = db.get_or_create_public_chat_session(world.link["id"], identifier, "anonymous")

    first = db.get_or_create_public_chat_session(AGENT, identifier, kind)
    db.add_public_chat_message(first.id, "user", "hi")
    again = db.get_or_create_public_chat_session(AGENT, identifier, kind)

    assert again.id == first.id != on_the_link.id
    assert (again.link_id, again.session_identifier, again.identifier_type) == (AGENT, identifier, kind)
    assert again.message_count == 1
    assert [r["id"] for r in world.sessions() if r["link_id"] == AGENT] == [first.id]


# ---------------------------------------------------------------------------
# The db layer's signature: the lookup names the kind
# ---------------------------------------------------------------------------

def test_the_lookup_is_by_identifier_and_kind(world, visitor):
    db, link = world.db, world.link["id"]

    for sent in SENT:
        assert db.get_public_chat_session_by_identifier(link, sent, "anonymous") is None
    for sent in SENT + [f"  {VISITOR} "]:
        assert db.get_public_chat_session_by_identifier(link, sent, "email").id == visitor.row_id


@pytest.mark.requires_postgres
def test_a_create_under_a_key_another_kind_holds_is_refused_without_reclaim(world, visitor):
    db, link = world.db, world.link["id"]
    in_use = _in_use_error(db)

    with pytest.raises(in_use) as refused:
        db.get_or_create_public_chat_session(link, VISITOR, "anonymous")
    assert VISITOR not in str(refused.value)

    anon = db.get_or_create_public_chat_session(link, PLAIN_ID, "anonymous")
    with pytest.raises(in_use):
        db.get_or_create_public_chat_session(link, PLAIN_ID, "email")
    assert world.session("anonymous", PLAIN_ID)["id"] == anon.id


@pytest.mark.requires_postgres
def test_reclaim_retires_an_anonymous_holder_and_no_other_kind(world):
    db, link = world.db, world.link["id"]

    earlier = db.get_or_create_public_chat_session(link, VISITOR, "anonymous")
    own = db.get_or_create_public_chat_session(link, VISITOR, "email", reclaim_identifier=True)
    assert own.identifier_type == "email" and own.id != earlier.id
    assert world.session("retired", f"retired:{earlier.id}") is not None
    # Asking again returns the same row and retires nothing more.
    assert db.get_or_create_public_chat_session(link, VISITOR, "email", reclaim_identifier=True).id == own.id

    held = db.get_or_create_public_chat_session(link, "t0123:u0456", "slack")
    with pytest.raises(_in_use_error(db)):
        db.get_or_create_public_chat_session(link, "T0123:U0456", "email", reclaim_identifier=True)
    assert world.session("slack", "t0123:u0456")["id"] == held.id


@pytest.mark.requires_postgres
def test_two_creators_reclaiming_one_key_converge_on_one_session(world):
    db, link = world.db, world.link["id"]
    earlier = db.get_or_create_public_chat_session(link, VISITOR, "anonymous")
    barrier = threading.Barrier(2)

    def worker():
        barrier.wait(timeout=10)
        return db.get_or_create_public_chat_session(link, VISITOR, "email", reclaim_identifier=True).id

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = [f.result() for f in [pool.submit(worker), pool.submit(worker)]]

    assert ids[0] == ids[1] != earlier.id
    assert sorted(r["identifier_type"] for r in world.sessions()) == ["email", "retired"]


def test_the_service_recognises_the_refusal_when_the_db_module_was_re_imported(world, monkeypatch):
    """Other suites re-import `db.public_chat` and can leave a second copy in
    `sys.modules`. The chat service must still catch the error the facade's own
    copy raises, so it takes the class through `database`."""
    import importlib.util

    import database

    facade_error = _in_use_error(world.db)
    assert database.SessionIdentifierInUseError is facade_error
    assert world.pcs.SessionIdentifierInUseError is facade_error

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    # A second copy of the db module sits in sys.modules (put back afterwards)...
    twin = load("db.public_chat", _BACKEND / "db" / "public_chat.py")
    assert twin.SessionIdentifierInUseError is not facade_error
    monkeypatch.setitem(sys.modules, "db.public_chat", twin)
    # ...and the service is imported while it is there, under a private name.
    service = load("_public_chat_service_1559", _BACKEND / "services" / "public_chat_service.py")

    assert service.SessionIdentifierInUseError is facade_error


@pytest.mark.requires_postgres
def test_an_integrity_error_that_is_not_a_key_collision_still_surfaces(world):
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        world.db.get_or_create_public_chat_session(world.link["id"], PLAIN_ID, None)
    assert world.sessions() == []
