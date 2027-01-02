"""Who a turn that names nobody is for.

`turn_tier_service.turn_actor` rates every turn from its row. Most rows name a
person: a user, a schedule's creator, the signed-in Workspace or room person,
the account a door matched, or the turn a continuation follows. A row that
names nobody is a **visitor** only when it came in through a door visitors
arrive by: a Slack, Telegram or WhatsApp message, a public link, a keyless MCP
connection, a paid call, an A2A call from outside the platform or a skill run
on a shared runner agent (`VISITOR_TRIGGERS`). Every other row that names nobody, from any producer,
including one added later, is a **shared person with nobody behind it**: no
shell, no Gemini/Codex/OpenCode turn and no owner-tier routes, whatever the
owner's `visitor_shell` switch says.

So work a shared person drives keeps that rating on every path that carries it
on: a task the agent sends itself or another agent from their turn, an
approved replay of a request it held, and the wake for an ask that recorded no
turn (that last one is pinned in `test_ent1225_continuation_tier.py`).
Such a turn also cannot place a phone call, with the switch on or off, and
while it runs the agent's key is refused owner-tier routes in every run on
the agent. A visitor's own turn at the door may place a call, and with the
switch on it leaves those routes open.

The rule half runs on the spec'd fake of `_turn_tier_world`; the producer half
runs the real `/task` row creation and the real skill-gate freeze on a real
database.
"""
from __future__ import annotations

import asyncio
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

_UNIT = Path(__file__).resolve().parent
_BACKEND = _UNIT.parents[1] / "src" / "backend"
for _p in (str(_BACKEND), str(_UNIT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _turn_tier_world import AGENT, World  # noqa: E402
from db_harness import db_backend, run as _hrun  # noqa: E402,F401

from config import PORTAL_SOURCE_CHANNEL  # noqa: E402
from database import db  # noqa: E402
from db.write_params import TaskExecutionFields  # noqa: E402
from db_models import UserCreate  # noqa: E402
from models import ParallelTaskRequest, User  # noqa: E402
from services import turn_tier_service as T  # noqa: E402

pytestmark = pytest.mark.unit

VISITOR_ROW = ("share", "visitor", None)
NOBODYS_ROW = ("share", "person", None)
SWITCH = pytest.mark.parametrize("visitor_shell", [True, False],
                                 ids=["visitor_shell-on", "visitor_shell-off"])


def _row(trigger, **fields):
    base = dict(id="e1", agent_name=AGENT, source_user_id=None, schedule_id=None,
                triggered_by=trigger, source_channel=None, source_user_email=None,
                source_agent_name=None, continues_execution_id=None,
                source_mcp_key_id=None, source_matched_user_id=None)
    base.update(fields)
    return SimpleNamespace(**base)


# The connector key of the DOORS below; any other key a row names is an agent's.
KEYS = {"k1": "connector"}


def _rated(row, visitor_shell):
    db_ = World(executions={"e1": row}, visitor_shell=visitor_shell, key_scopes=KEYS)
    tier, kind, person = T.turn_actor(db_, AGENT, "e1")
    return (tier, kind, person), db_


# ---------------------------------------------------------------------------
# the rule
# ---------------------------------------------------------------------------

# Each door, as its producer writes the row when the door matched no account.
DOORS = [
    ("slack", _row("slack", source_channel="slack")),
    ("telegram", _row("telegram", source_channel="telegram")),
    ("whatsapp", _row("whatsapp", source_channel="whatsapp")),
    ("public-link", _row("public")),
    ("public-link-with-a-typed-address", _row("public", source_user_email="olga@example.com")),
    # A Workspace feedback filing: `public` with the client's address and no portal stamp.
    ("workspace-feedback-filing", _row("public", source_user_email="client@example.org")),
    ("keyless-mcp", _row("mcp", source_user_email="someone@example.org")),
    # A connector key's turn (#5227): the key on the row and nobody else.
    ("connector-key", _row("mcp", source_mcp_key_id="k1", source_mcp_key_name="connector-a-key")),
    ("paid-call", _row("paid")),
    ("a2a-from-outside", _row("a2a")),
    # abilityai/trinity-enterprise#1766: a library skill run on a shared runner,
    # which names its calling agent and nobody else.
    ("skill-run", _row("skill_run", source_agent_name="caller-agent")),
    ("door-label-in-capitals", _row("TELEGRAM")),
]


@SWITCH
@pytest.mark.parametrize("row", [d[1] for d in DOORS], ids=[d[0] for d in DOORS])
def test_a_row_from_a_visitor_door_that_matched_nobody_is_a_visitor(row, visitor_shell):
    triple, db_ = _rated(row, visitor_shell)
    assert triple == VISITOR_ROW
    assert T.shell_allowed(db_, AGENT, *triple[:2]) is visitor_shell
    assert T.restricts_owner_tier(db_, AGENT, *triple[:2]) is (not visitor_shell)
    assert T.restricts_standing_work(db_, AGENT, *triple[:2]) is True


# Every trigger the platform writes that is not a visitor door and not set up at
# owner tier, written with nobody on the row; plus the empty, missing and
# not-yet-invented labels.
ELSEWHERE = [
    "agent", "self_task", "fan_out", "chat", "session", "room", "voice", "voip", "retry",
    "approved_action",
    # continuations that recorded no turn
    "caller_wake", "operator_response", "operator_ending", "skill_gate",
    "", None, "a-trigger-added-later",
]


@SWITCH
@pytest.mark.parametrize("trigger", ELSEWHERE, ids=lambda t: repr(t))
def test_a_row_from_anywhere_else_that_names_nobody_is_a_shared_person(trigger, visitor_shell):
    triple, db_ = _rated(_row(trigger), visitor_shell)
    assert triple == NOBODYS_ROW
    assert T.shell_allowed(db_, AGENT, *triple[:2]) is False
    assert T.restricts_owner_tier(db_, AGENT, *triple[:2]) is True
    assert T.restricts_standing_work(db_, AGENT, *triple[:2]) is True


@SWITCH
def test_a_door_column_on_a_row_that_is_not_a_door_rates_nobody(visitor_shell):
    triple, _ = _rated(_row("agent", source_matched_user_id=2), visitor_shell)
    assert triple == NOBODYS_ROW


def test_the_doors_and_the_owner_configured_triggers_do_not_overlap():
    assert not (T.VISITOR_TRIGGERS & T.OWNER_CONFIGURED_TRIGGERS)
    assert not (T.VISITOR_TRIGGERS & T.CONTINUATION_TRIGGERS)
    # Every door that may record a matched account is a door visitors arrive by.
    assert T.DOOR_TRIGGERS <= T.VISITOR_TRIGGERS


def test_every_channel_adapter_is_a_visitor_door():
    """A message channel's row is written `triggered_by=<its channel_type>`
    (`message_router`). A new channel stays a shared person until it is named
    a door here, so this asks for the decision when one is added."""
    names = set()
    for path in sorted((_BACKEND / "adapters").glob("*.py")):
        source = path.read_text()
        for match in re.finditer(r"def channel_type\(self\)[^:]*:\s*(?:\"\"\"[\s\S]*?\"\"\"\s*)?"
                                 r"return \"([a-z_]+)\"", source):
            names.add(match.group(1))
    assert names == {"slack", "telegram", "whatsapp"}
    assert names <= T.VISITOR_TRIGGERS


# ---------------------------------------------------------------------------
# the producers, on a real database
# ---------------------------------------------------------------------------

OWNER, OWNER_EMAIL = "zqpr-owner", "zqpr-owner@example.com"
CLIENT_EMAIL = "zqpr-client@example.org"   # a Workspace client with no account
A, B = "zqpr-agent", "zqpr-sibling"


@pytest.fixture
def world(db_backend):
    db.create_user(UserCreate(username=OWNER, role="operator", email=OWNER_EMAIL))
    db.create_user(UserCreate(username="zqpr-member", role="operator",
                              email="zqpr-member@example.com"))
    for agent in (A, B):
        db.register_agent_owner(agent, OWNER)
        db.set_guardrails_config(agent, {"visitor_shell": True})
    db.add_agent_permission(A, B, created_by=OWNER)
    ids = {u: db.get_user_by_username(u)["id"] for u in (OWNER, "zqpr-member")}
    return SimpleNamespace(ids=ids)


def _key(world, acting) -> User:
    user = User(id=world.ids[OWNER], username=OWNER, email=OWNER_EMAIL, role="operator",
                agent_name=A, mcp_scope="agent", mcp_key_id="k-" + A,
                mcp_key_name=f"agent-{A}-key")
    user._acting_execution_id = acting
    return user


def _workspace_client_turn(world):
    return db.create_task_execution(
        agent_name=A, message="hello", triggered_by="public",
        fields=TaskExecutionFields(source_channel=PORTAL_SOURCE_CHANNEL,
                                   source_user_email=CLIENT_EMAIL,
                                   source_channel_chat_id="chat-1")).id


def _unreadable_schedule_run(world):
    row = db.create_task_execution(agent_name=A, message="brief", triggered_by="schedule",
                                   fields=TaskExecutionFields())
    _hrun("UPDATE schedule_executions SET schedule_id = :s WHERE id = :i",
          s="s-" + uuid.uuid4().hex[:8], i=row.id)
    return row.id


def _matched_account_suspended_since(world):
    member = world.ids["zqpr-member"]
    _hrun("UPDATE users SET suspended_at = '2026-12-01T00:00:00Z' WHERE id = :i", i=member)
    return db.create_task_execution(
        agent_name=A, message="hi", triggered_by="telegram",
        fields=TaskExecutionFields(source_channel="telegram",
                                   source_matched_user_id=member)).id


# Turns rated a shared person with no account.
PARENTS = [_workspace_client_turn, _unreadable_schedule_run, _matched_account_suspended_since]


async def _send_task(world, *, parent, target, request_parent=None):
    """`/task`'s own trigger derivation and row creation, as the agent's key
    acting in `parent` sends it through the platform's MCP tool."""
    from services import chat_execution_service as CE

    key = _key(world, parent)
    derived = CE.derive_source_and_trigger(
        name=target, x_source_agent=A, x_via_mcp="true", x_event_trigger=None,
        x_internal_secret=None, current_user=key)
    execution_id, *_ = await CE.create_task_execution_and_activities(
        request=ParallelTaskRequest(message="summarise the notes",
                                    parent_execution_id=request_parent),
        name=target, current_user=key, x_source_agent=A,
        triggered_by=derived.triggered_by, is_self_task=derived.is_self_task,
        idem=SimpleNamespace(enabled=False, replay=False))
    return execution_id


@pytest.mark.parametrize("target", [A, B], ids=["self-task", "call-to-another-agent"])
@pytest.mark.parametrize("make_parent", PARENTS, ids=lambda f: f.__name__.strip("_"))
def test_a_task_sent_from_a_turn_for_a_person_with_no_account_is_that_persons(
        world, make_parent, target):
    parent = make_parent(world)
    assert T.turn_actor(db, A, parent) == NOBODYS_ROW

    child = asyncio.run(_send_task(world, parent=parent, target=target))
    row = db.get_execution(child)
    assert row.triggered_by == ("self_task" if target == A else "agent")
    assert row.source_user_id is None

    tier, kind, person = T.turn_actor(db, target, child)
    assert (tier, kind, person) == NOBODYS_ROW
    assert T.shell_allowed(db, target, tier, kind) is False
    assert T.restricts_owner_tier(db, target, tier, kind) is True


def test_a_task_that_inherits_the_workspace_thread_is_still_that_person(world):
    parent = _workspace_client_turn(world)
    child = asyncio.run(_send_task(world, parent=parent, target=A, request_parent=parent))
    assert db.get_execution(child).source_channel == PORTAL_SOURCE_CHANNEL
    assert T.turn_actor(db, A, child) == NOBODYS_ROW


@pytest.mark.parametrize("trigger", ["chat", "agent", "fan_out", "session", "voice"])
def test_every_producer_that_stamps_the_acting_turns_person_rates_nobody_a_shared_person(
        world, trigger):
    """`/chat`, fan-out, the Session tab and the voice turn stamp only
    `turn_origin_user_id` / `turn_origin_email`, which name nobody for a
    person with no account."""
    key = _key(world, _workspace_client_turn(world))
    assert T.turn_origin_user_id(db, key) is None
    child = db.create_task_execution(
        agent_name=A, message="summarise the notes", triggered_by=trigger,
        fields=TaskExecutionFields(
            source_user_id=T.turn_origin_user_id(db, key),
            source_user_email=T.turn_origin_email(db, key, key.email),
            source_agent_name=A if trigger in ("agent", "fan_out") else None,
            source_mcp_key_id=key.mcp_key_id)).id
    tier, kind, _ = T.turn_actor(db, A, child)
    assert (tier, kind) == ("share", "person")
    assert T.shell_allowed(db, A, tier, kind) is False


def test_a_visitors_own_turn_keeps_the_shell_and_the_task_it_sends_does_not(world):
    """The owner's switch is for the visitor at the door. What that turn sends
    on is rated without it: who drove it is not on the row."""
    door = db.create_task_execution(agent_name=A, message="hello", triggered_by="public",
                                    fields=TaskExecutionFields()).id
    tier, kind, _ = T.turn_actor(db, A, door)
    assert (tier, kind) == ("share", "visitor")
    assert T.shell_allowed(db, A, tier, kind) is True

    child = asyncio.run(_send_task(world, parent=door, target=A))
    tier, kind, _ = T.turn_actor(db, A, child)
    assert (tier, kind) == ("share", "person")
    assert T.shell_allowed(db, A, tier, kind) is False


class _Held(Exception):
    pass


def test_an_approved_replay_of_a_held_task_rates_as_the_task_would_have(world, monkeypatch):
    """The skill gate holds a `/task` sent from a Workspace client's turn. The
    replay the approval runs (`_replay_actor`, the row `_dispatch_approved`
    writes) is rated as the un-held row: a shared person, never a visitor, so
    an owner's approval may run it as the owner's own turn."""
    from services import chat_execution_service as CE
    from services import skill_gate_service as GATE

    parent = _workspace_client_turn(world)
    key = _key(world, parent)
    request = ParallelTaskRequest(message="/some-skill summarise the notes", async_mode=True,
                                  parent_execution_id=parent)

    channel = CE._inherited_channel_context(request, current_user=key, x_source_agent=A)
    unheld = db.create_task_execution(
        agent_name=B, message=request.message, triggered_by="agent",
        fields=TaskExecutionFields(
            source_user_id=T.turn_origin_user_id(db, key),
            source_user_email=T.turn_origin_email(db, key, key.email),
            source_agent_name=A, source_channel=channel[0], source_channel_chat_id=channel[1],
            source_channel_thread=channel[2], source_channel_agent=channel[3],
            source_channel_client=channel[4],
            continues_execution_id=T.turn_origin_execution_id(db, key))).id
    assert T.turn_actor(db, B, unheld) == NOBODYS_ROW

    held = {}

    async def _enforce(name, **kw):
        held.update(kw, name=name)
        raise _Held()

    async def _depth(**kw):
        return 1

    monkeypatch.setattr(GATE, "enforce", _enforce)
    monkeypatch.setattr(CE, "_no_return_path", lambda *a, **k: False)
    monkeypatch.setattr(CE.dispatch_admission_service, "enforce_inter_agent_depth", _depth)
    with pytest.raises(_Held):
        asyncio.run(CE.dispatch_parallel_task(
            request=request, name=B, current_user=key, container=None, x_source_agent=A,
            x_via_mcp=True, idempotency_key=None, x_event_trigger=None,
            x_internal_secret=None, x_trinity_execution_id=parent))

    frozen = held["dispatch"]
    record = {"request_id": "r-held", "agent_name": B, "dispatch": frozen,
              "triggered_by": held.get("triggered_by"), "request_text": request.message}
    tier, kind, person = T.turn_actor(db, B, execution=GATE._replay_actor(record, frozen))
    assert (tier, kind, person) == NOBODYS_ROW
    assert T.shell_allowed(db, B, tier, kind) is False
    assert GATE._replays_without_shell(record) is True


# ---------------------------------------------------------------------------
# what else such a turn cannot do: place a phone call, or leave the
# owner-tier routes open while it runs
# ---------------------------------------------------------------------------

def _acting_key():
    """The agent's own key, acting in the turn `e1`. It resolves to the agent's
    owner, as an agent's key always does."""
    from _turn_tier_world import OWNER_ID, USERS

    username, role, _name, email = USERS[OWNER_ID]
    return SimpleNamespace(id=OWNER_ID, username=username, role=role, email=email,
                           agent_name=AGENT, mcp_scope="agent", _acting_execution_id="e1")


def _call_from(row, visitor_shell, monkeypatch):
    """Run the real call route from the turn `row`; return what it handed the
    call service and the refusal, if any."""
    from unittest.mock import AsyncMock

    from fastapi import HTTPException
    from models import VoipCallRequest
    from routers import voip

    placed = {}

    async def _place(**kw):
        placed.update(kw)
        return {"call_id": "voip_x", "status": "ringing", "to_number": kw["to_number"]}

    monkeypatch.setattr(voip, "db", World(executions={"e1": row}, visitor_shell=visitor_shell,
                                         key_scopes=KEYS))
    monkeypatch.setattr(voip, "_require_enabled", lambda: None)
    monkeypatch.setattr(voip, "assert_tool_allowed", lambda *a, **k: None)
    monkeypatch.setattr(voip.voip_service, "place_outbound_call", _place)
    monkeypatch.setattr(voip.platform_audit_service, "log", AsyncMock())
    try:
        asyncio.run(voip.place_voip_call(VoipCallRequest(to_number="+14155550100"), AGENT,
                                         current_user=_acting_key(), idempotency_key=None))
    except HTTPException as refused:
        return placed, refused
    return placed, None


@SWITCH
@pytest.mark.parametrize("trigger", ELSEWHERE, ids=lambda t: repr(t))
def test_a_turn_that_names_nobody_away_from_a_visitors_door_cannot_place_a_call(
        trigger, visitor_shell, monkeypatch):
    """A phone call is refused from a turn for a person the platform cannot
    name (trinity-enterprise#1392). A row that names nobody and did not come
    in through a visitor's door is such a turn, whatever the visitor switch
    says: a task the agent sent while acting for a person with no account or
    for a visitor, the wake for an ask that recorded no turn (whoever
    answered, the owner included), a call's own follow-up turn."""
    placed, refused = _call_from(_row(trigger), visitor_shell, monkeypatch)
    assert placed == {}
    assert refused is not None and refused.status_code == 403
    assert refused.detail["reason"] == "call_not_available_in_this_turn"


@SWITCH
@pytest.mark.parametrize("row", [d[1] for d in DOORS], ids=[d[0] for d in DOORS])
def test_a_visitors_own_turn_at_the_door_places_the_call_for_nobody(row, visitor_shell, monkeypatch):
    placed, refused = _call_from(row, visitor_shell, monkeypatch)
    assert refused is None
    assert (placed["turn_user_id"], placed["turn_user_email"]) == (None, None)


def _running(*rows):
    db_ = World(visitor_shell=True, key_scopes=KEYS)
    db_.get_running_turn_attribution = lambda agent: list(rows)
    return db_


@pytest.mark.parametrize("trigger", ELSEWHERE, ids=lambda t: repr(t))
def test_while_a_turn_that_names_nobody_runs_the_agents_key_is_refused_owner_tier_routes(trigger):
    """Read from the ledger, so it holds for every run on the agent while that
    turn runs, the owner's own included, as it does during any shared person's
    turn. With the visitor switch on this is new for these rows; with it off a
    visitor's turn closes them too."""
    assert T.running_turn_restricts(_running(_row(trigger)), AGENT) is True


@pytest.mark.parametrize("row", [d[1] for d in DOORS], ids=[d[0] for d in DOORS])
def test_while_a_visitors_own_turn_runs_with_the_switch_on_the_owner_tier_routes_stay_open(row):
    assert T.running_turn_restricts(_running(row), AGENT) is False
