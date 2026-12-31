"""An agent's key is rated by whose key it is (trinity-enterprise#1844).

The viewer tier (trinity-enterprise#875) asked what KIND of caller it had, never
WHOSE key it was: every agent key outside a shared person's turn got the full
view on every agent it could reach. The full view is the five routes that
return the container's shared state (the chat history, the live activity, the
raw log), every execution row, the two fleet lists and the hidden half of the
Files listing.

The rule, in `dependencies.agent_key_is_share_viewer`:

  * the agent's own key on its own agent: the full view, before any lookup;
  * another agent's key: the full view only when the key's owner is the
    target's RECORDED owner and the key may reach it (a call permission, or it
    spawned it); otherwise it reads as a person the agent is shared with;
  * the owner's admin role does not count, and no agent's key gets the full
    view of the system agent;
  * a key in a shared person's turn reads as that person, as before (ent#926);
  * the system, ops and connector keys are not agent keys: unchanged.

Every row calls the real handler with the real tier (`agent_viewer_tier`,
`viewer_row_scope`, `agent_may_reach`, `owner_owns_agent`); only the leaf
lookups are stubbed, and every stub sits on the shared `db` object: the suite
drops `dependencies` from `sys.modules` before each test, so a helper that
imports it inside a function (`_caller_tier`, `viewer_own_rows`) runs a second
copy of the module, and a stub on a module attribute would not reach it.
"Passed" is the step right after the tier check.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

import dependencies as dep
from routers import activities, agents, chat, executions, fan_out, schedules, voice
from services import file_path_policy as policy
from services.agent_service import files as files_service
from services.agent_service import helpers, queue

pytestmark = pytest.mark.unit

OWNER_ID, ADMIN_ID, MATE_ID = 1, 2, 7
USERS = {
    OWNER_ID: {"username": "owner", "role": "user"},
    ADMIN_ID: {"username": "admin", "role": "admin"},
    MATE_ID: {"username": "teammate", "role": "user"},
}
IDS = {user["username"]: uid for uid, user in USERS.items()}

TARGET = "target-agent"            # recorded owner: owner; shared with teammate
SIBLING = "sibling"                # the owner's second agent; may call TARGET
OUTSIDER = "teammates-agent"       # the teammate's own agent; may call TARGET
ADMINS = "admins-agent"            # an admin's agent; may call everything below
ADMIN_TARGET = "admin-owned-agent"  # recorded owner: the admin (a default install)
PARENT, CHILD = "parent-agent", "child-agent"   # PARENT spawned CHILD; no call permission
STRANGER = "stranger"              # the owner's agent with no way to reach TARGET
SYSTEM = "trinity-system"

OWNERS = {
    TARGET: "owner", SIBLING: "owner", OUTSIDER: "teammate", ADMINS: "admin",
    ADMIN_TARGET: "admin", PARENT: "owner", CHILD: "owner", STRANGER: "owner", SYSTEM: "admin",
}
EDGES = {(SIBLING, TARGET), (OUTSIDER, TARGET), (ADMINS, TARGET), (ADMINS, ADMIN_TARGET), (ADMINS, SYSTEM)}
SPAWNED = {(PARENT, CHILD)}
#: The key's agent's RUNNING rows, as `db.get_running_turn_attribution` returns them.
RUNNING: list = []
EXECUTIONS: dict = {}


def _p(username, scope=None, **extra):
    return SimpleNamespace(
        id=IDS[username], username=username, role=USERS[IDS[username]]["role"], mcp_scope=scope,
        email=f"{username}@example.com", agent_name=extra.pop("agent_name", None),
        connector_agent=extra.pop("connector_agent", None), portal_delegate=False,
        is_event_loopback=False, vouched_source_agent=None, mcp_key_id=None, mcp_key_name=None,
        _acting_execution_id=extra.pop("run", None), **extra,
    )


def _key(agent, run=None):
    """`agent`'s own key: it resolves to the agent's owner, carrying their role."""
    return _p(OWNERS[agent], scope="agent", agent_name=agent, run=run)


CALLERS = {
    "own key": lambda: _key(TARGET),
    "same owner, may call": lambda: _key(SIBLING),
    "owner only shared, may call": lambda: _key(OUTSIDER),
    "admin's agent, target is another owner's": lambda: _key(ADMINS),
    "system key": lambda: _p("admin", scope="system"),
    "owner": lambda: _p("owner"),
    "shared person": lambda: _p("teammate"),
}
FULL = ["own key", "same owner, may call", "system key", "owner"]
REFUSED = ["owner only shared, may call", "admin's agent, target is another owner's", "shared person"]


@pytest.fixture(autouse=True)
def _world(monkeypatch):
    asked = []
    monkeypatch.setattr(dep.db, "get_agent_owner", lambda name: asked.append(name) or (
        {"owner_username": OWNERS[name], "is_system": name == SYSTEM} if name in OWNERS else None))
    monkeypatch.setattr(dep.db, "is_agent_permitted", lambda a, t: (a, t) in EDGES)
    # `_spawned_by_caller`: the child names its parent and the parent's key id.
    parents = {child: parent for parent, child in SPAWNED}
    monkeypatch.setattr(dep.db, "get_agent_ephemeral_info", lambda t: (
        {"spawned_by_agent": parents[t], "spawned_by_key_id": f"key-of-{parents[t]}"} if t in parents else None))
    monkeypatch.setattr(dep.db, "get_agent_mcp_api_key", lambda a: SimpleNamespace(id=f"key-of-{a}"))
    monkeypatch.setattr(dep.db, "can_user_share_agent", lambda u, a: u == "admin" or OWNERS.get(a) == u)
    monkeypatch.setattr(dep.db, "can_user_access_agent", lambda u, a: True)
    monkeypatch.setattr(dep.db, "get_user_by_id", lambda uid: USERS.get(uid))
    monkeypatch.setattr(dep.db, "get_execution", lambda run: EXECUTIONS.get(run))
    monkeypatch.setattr(dep.db, "get_schedule", lambda sid: None)
    RUNNING.clear()
    EXECUTIONS.clear()
    monkeypatch.setattr(dep.db, "get_running_turn_attribution",
                        lambda agent: [r for r in RUNNING if r["agent_name"] == agent])
    return asked


def run(coro):
    return asyncio.run(coro)


def _shared_turn(agent, person=MATE_ID):
    """`person` is chatting with `agent`, which is only shared with them."""
    assert OWNERS[agent] != USERS[person]["username"], "their own agent would be an owner turn"
    EXECUTIONS["e-shared"] = SimpleNamespace(
        agent_name=agent, source_user_id=person, triggered_by="user", status="running")
    RUNNING[:] = [dict(agent_name=agent, source_user_id=person, triggered_by="user", id="e-shared")]
    return _key(agent, run="e-shared")


# ---------------------------------------------------------------------------
# 1-7. The five routes that return the container's shared state
# ---------------------------------------------------------------------------

async def _history(who, target):
    return await chat.get_agent_chat_history(name=target, current_user=who)


async def _activity(who, target):
    return await chat.get_agent_activity(name=target, current_user=who)


async def _activity_detail(who, target):
    return await chat.get_agent_activity_detail(tool_id="t1", name=target, current_user=who)


async def _clear_activity(who, target):
    return await chat.clear_agent_activity(name=target, current_user=who)


async def _logs(who, target):
    return await agents.get_agent_logs_endpoint(target, MagicMock(), who, 10)


#: route -> (the handler, what it answers right after the tier check on a stopped agent)
SHARED_STATE = {
    "GET chat/history": (_history, (503, "Agent UI not enabled for this agent")),
    "GET activity": (_activity, None),
    "GET activity/{tool_id}": (_activity_detail, (400, "Agent is not running")),
    "DELETE activity": (_clear_activity, None),
    "GET logs": (_logs, None),
}


@pytest.fixture
def stopped_agent(monkeypatch):
    """A container that exists and is stopped: every handler here reaches its
    tier check, and none reaches the agent. (`chat/history` looks the container
    up BEFORE the check, so a missing container would end the test early.)"""
    box = SimpleNamespace(status="stopped", logs=lambda tail: b"line")
    monkeypatch.setattr(chat, "get_agent_container", lambda n: box)
    monkeypatch.setattr(chat, "is_pull_pilot_agent", lambda n: False)
    monkeypatch.setattr(agents, "get_agent_container", lambda n: box)


def _answer(route, who, target=TARGET):
    """"refused": the share-tier 403. "passed": the handler went past the check."""
    handler, after = SHARED_STATE[route]
    try:
        run(handler(who, target))
    except HTTPException as exc:
        if exc.status_code == 403:
            assert exc.detail == dep.SHARED_STATE_OWNER_TIER_DETAIL
            assert exc.detail["code"] == "owner_tier_path"
            return "refused"
        assert (exc.status_code, exc.detail) == after, "an answer that is neither the refusal nor the next step"
    return "passed"


@pytest.mark.parametrize("route", SHARED_STATE)
@pytest.mark.parametrize("caller", ["owner only shared, may call", "admin's agent, target is another owner's"])
def test_another_agents_key_is_refused_the_shared_state_of_an_agent_its_owner_does_not_own(
        stopped_agent, route, caller):
    assert _answer(route, CALLERS[caller]()) == "refused"


@pytest.mark.parametrize("route", SHARED_STATE)
@pytest.mark.parametrize("caller", FULL)
def test_the_own_key_a_same_owner_key_the_system_key_and_the_owner_still_pass(stopped_agent, route, caller):
    assert _answer(route, CALLERS[caller]()) == "passed"


@pytest.mark.parametrize("route", SHARED_STATE)
def test_a_shared_person_is_refused_as_before(stopped_agent, route):
    assert _answer(route, CALLERS["shared person"]()) == "refused"


@pytest.mark.parametrize("route", SHARED_STATE)
def test_an_admins_agent_keeps_the_full_view_of_an_agent_the_admin_is_the_recorded_owner_of(
        stopped_agent, route):
    """The default install: the admin created every agent, so nothing changes there."""
    assert _answer(route, _key(ADMINS), ADMIN_TARGET) == "passed"


@pytest.mark.parametrize("route", SHARED_STATE)
def test_an_agent_keeps_the_full_view_of_an_agent_it_spawned_without_a_call_permission(stopped_agent, route):
    assert (PARENT, CHILD) not in EDGES
    assert _answer(route, _key(PARENT), CHILD) == "passed"


@pytest.mark.parametrize("principal", [
    _p("admin", scope="system"), _p("admin", scope="ops"), _p("admin", scope="ops_write"),
    _p("owner", scope="connector", connector_agent=TARGET),
], ids=["system", "ops", "ops_write", "connector"])
def test_a_key_that_is_no_agents_key_is_not_rated_by_owner(principal, _world):
    """They carry no agent name, so the rule never asks who owns the target."""
    assert dep.agent_viewer_tier(principal, TARGET) == dep.VIEWER_KEY
    assert dep.viewer_row_scope(principal, TARGET) is None
    assert _world == []


def test_the_agents_own_key_is_answered_before_any_lookup(_world):
    assert dep.agent_viewer_tier(_key(TARGET), TARGET) == dep.VIEWER_KEY
    assert _world == [], "the own agent needs no owner record"


# ---------------------------------------------------------------------------
# 8. A shared person's turn is unchanged, and it is asked first
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("agent,person", [
    (SIBLING, MATE_ID),      # a same-owner key must not keep the full view there
    (TARGET, MATE_ID),       # the agent's own key
    (OUTSIDER, OWNER_ID),    # another owner's key: the rows are the PERSON's, not the key owner's
    (ADMINS, MATE_ID),
])
def test_a_key_in_a_shared_persons_turn_still_reads_as_that_person(stopped_agent, agent, person):
    """ent#926: the key acts for whoever chats with its agent."""
    key = _shared_turn(agent, person)
    assert dep.acting_turn_user_id(key) == person
    assert dep.agent_viewer_tier(key, TARGET) == dep.VIEWER_SHARE
    assert dep.viewer_row_scope(key, TARGET) == person
    assert helpers.viewer_own_rows(key) == (person, [])
    assert _answer("GET chat/history", key) == "refused"


def test_a_shared_turn_is_decided_before_the_owner_is_asked(_world):
    key = _shared_turn(SIBLING)
    assert dep.agent_viewer_tier(key, TARGET) == dep.VIEWER_SHARE
    assert _world == [], "the turn answers; whose key it is does not matter there"


# ---------------------------------------------------------------------------
# 9. Execution reads follow the same tier
# ---------------------------------------------------------------------------

class Passed(Exception):
    """Raised by the first call after a gate: the caller got past it."""


def _row(rid, uid, agent=TARGET):
    return SimpleNamespace(id=rid, agent_name=agent, source_user_id=uid, execution_log=None,
                           started_at=None, completed_at=None, status="success")


#: caller -> the user id its execution reads are narrowed to (None: every row)
ROW_SCOPE = [
    ("own key", None), ("same owner, may call", None), ("system key", None), ("owner", None),
    ("owner only shared, may call", MATE_ID), ("admin's agent, target is another owner's", ADMIN_ID),
    ("shared person", MATE_ID),
]


@pytest.mark.parametrize("caller,scope", ROW_SCOPE)
def test_the_row_scope_is_the_key_owners_id_on_an_agent_the_owner_does_not_own(caller, scope):
    assert dep.viewer_row_scope(CALLERS[caller](), TARGET) == scope


@pytest.mark.parametrize("caller,scope", ROW_SCOPE)
def test_the_execution_list_is_narrowed_in_sql(monkeypatch, caller, scope):
    seen = []
    monkeypatch.setattr(schedules.db, "get_agent_executions_summary",
                        lambda name, limit=50, **kw: seen.append(kw) or (_ for _ in ()).throw(Passed()))
    with pytest.raises(Passed):
        run(schedules.get_agent_executions(TARGET, 50, CALLERS[caller]()))
    assert seen == [{} if scope is None else {"source_user_id": scope}]


def _detail(monkeypatch, row):
    monkeypatch.setattr(schedules.db, "get_execution", lambda eid: row)
    monkeypatch.setattr(schedules.skill_gate_map_service, "self_approved_flags", MagicMock(side_effect=Passed))


@pytest.mark.parametrize("caller", ["owner only shared, may call", "admin's agent, target is another owner's"])
def test_another_agents_key_gets_the_uniform_404_for_a_run_its_owner_did_not_start(monkeypatch, caller):
    _detail(monkeypatch, _row("e1", OWNER_ID))
    with pytest.raises(HTTPException) as exc:
        run(schedules.get_execution(TARGET, "e1", CALLERS[caller]()))
    assert (exc.value.status_code, exc.value.detail) == (404, "Execution not found")
    with pytest.raises(HTTPException) as exc:
        run(schedules.get_execution_log(TARGET, "e1", CALLERS[caller]()))
    assert exc.value.status_code == 404


def test_another_agents_key_still_reads_the_run_it_dispatched(monkeypatch):
    """A run an agent's key dispatches outside a shared person's turn records
    the key's owner (`turn_origin_user_id`), so its own delegation stays readable."""
    key = _key(OUTSIDER)
    _detail(monkeypatch, _row("e1", key.id))
    with pytest.raises(Passed):
        run(schedules.get_execution(TARGET, "e1", key))


@pytest.mark.parametrize("caller", ["own key", "same owner, may call", "system key"])
def test_a_key_with_the_full_view_reads_anyones_run(monkeypatch, caller):
    _detail(monkeypatch, _row("e1", MATE_ID))
    with pytest.raises(Passed):
        run(schedules.get_execution(TARGET, "e1", CALLERS[caller]()))


@pytest.mark.parametrize("caller,scope", ROW_SCOPE)
def test_a_schedules_history_and_a_fan_out_batch_follow_the_row_scope(monkeypatch, caller, scope):
    seen = []
    monkeypatch.setattr(schedules.db, "get_schedule",
                        lambda sid: SimpleNamespace(agent_name=TARGET, id=sid, owner_id=OWNER_ID))
    monkeypatch.setattr(schedules.db, "get_schedule_executions", lambda sid, limit=50, **k: seen.append(k) or [])
    assert run(schedules.get_schedule_executions(TARGET, "s1", 50, CALLERS[caller]())) == []
    monkeypatch.setattr(fan_out.db, "get_fan_out_executions", lambda a, f, *args, **k: seen.append(k) or [])
    with pytest.raises(HTTPException) as exc:        # no rows -> the uniform 404
        run(fan_out.get_fan_out_status("fo_abc", TARGET, CALLERS[caller]()))
    assert exc.value.status_code == 404
    if scope is None:
        assert seen == [{}, {}]
    else:
        assert seen == [{"source_user_id": scope, "include_unattributed": False}, {"source_user_id": scope}]


@pytest.mark.parametrize("caller,scope", ROW_SCOPE)
def test_the_live_stream_asks_for_the_row_only_below_the_full_view(monkeypatch, caller, scope):
    monkeypatch.setattr(chat.db, "get_execution", lambda eid: _row("e1", OWNER_ID))
    monkeypatch.setattr(chat, "get_agent_container", lambda n: None)     # the step after the gate
    with pytest.raises(HTTPException) as exc:
        run(chat.stream_execution_log("e1", TARGET, CALLERS[caller]()))
    expected = "Agent not found" if scope in (None, OWNER_ID) else "Execution not found"
    assert (exc.value.status_code, exc.value.detail) == (404, expected)


class _FakeAgentClient:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url):
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: self._payload)


@pytest.mark.parametrize("caller,scope", ROW_SCOPE)
def test_the_running_list_the_queue_and_the_capacity_slots_follow_the_row_scope(monkeypatch, caller, scope):
    rows = {"owners": _row("owners", OWNER_ID), "mates": _row("mates", MATE_ID),
            "admins": _row("admins", ADMIN_ID), "scheduled": _row("scheduled", None)}
    visible = sorted(rows) if scope is None else sorted(k for k, r in rows.items() if r.source_user_id == scope)

    payload = {"executions": [{"execution_id": k, "pid": 1, "started_at": "t", "metadata": {}} for k in rows]}
    monkeypatch.setattr(chat, "get_agent_container", lambda n: SimpleNamespace(status="running"))
    monkeypatch.setattr(chat, "agent_httpx_client", lambda n, timeout=0: _FakeAgentClient(payload))
    monkeypatch.setattr(chat.db, "get_execution", lambda eid: rows.get(eid))
    out = run(chat.get_agent_running_executions(TARGET, CALLERS[caller]()))
    assert sorted(e["execution_id"] for e in out["executions"]) == visible

    status = {"agent_name": TARGET, "is_busy": True, "queue_length": 4, "current_execution": None,
              "queued_executions": [{"id": k, "source_user_id": r.source_user_id, "message": k}
                                    for k, r in rows.items()]}
    narrowed = queue._narrow_queue_status(status, TARGET, CALLERS[caller]())
    assert sorted(q["id"] for q in narrowed["queued_executions"]) == visible

    from routers import agent_config
    import services.capacity_manager as cm
    import services.settings_service as ss
    slots = [SimpleNamespace(slot_number=i, execution_id=k, started_at="t", duration_seconds=1.0,
                             message_preview=f"preview of {k}") for i, k in enumerate(rows, 1)]
    state = SimpleNamespace(slots=slots, active_slots=4, available_slots=0)
    monkeypatch.setattr(agent_config, "assert_agent_access", lambda u, a: None)
    monkeypatch.setattr(agent_config, "get_agent_container", lambda n: SimpleNamespace(status="running"))
    monkeypatch.setattr(agent_config.db, "get_max_parallel_tasks", lambda n: 4)
    monkeypatch.setattr(agent_config.db, "get_execution", lambda eid: rows.get(eid))
    monkeypatch.setattr(cm, "get_capacity_manager",
                        lambda: SimpleNamespace(get_slot_state=AsyncMock(return_value=state)))
    monkeypatch.setattr(ss, "get_max_parallel_tasks_ceiling", lambda: 8)
    monkeypatch.setattr(ss, "clamp_to_ceiling", lambda v: v)
    shown = run(agent_config.get_agent_capacity(TARGET, CALLERS[caller]()))
    assert sorted(s.execution_id for s in shown.slots) == visible


# ---------------------------------------------------------------------------
# 10. The two fleet lists
# ---------------------------------------------------------------------------

def _roster(monkeypatch, names):
    """What `get_accessible_agents` answers for an agent key: its reach, each
    agent marked by RECORDED owner (`owner_username` equality, never the role)."""
    def fake(user):
        return [{"name": n, "is_owner": OWNERS[n] == user.username, "is_system": n == SYSTEM} for n in names]
    _set_roster(monkeypatch, fake)


def _set_roster(monkeypatch, fake):
    # The fleet router binds `viewer_own_rows` at import; patch every copy of the
    # helpers globals the code under test can reach, with setitem only (see the
    # same note in test_ent875_exec_control_routes.py).
    scopes = {id(helpers.__dict__): helpers.__dict__}
    for fn in (helpers.viewer_own_rows, getattr(executions, "viewer_own_rows", None),
               getattr(activities, "viewer_own_rows", None)):
        if fn is not None:
            scopes.setdefault(id(fn.__globals__), fn.__globals__)
    for scope in scopes.values():
        monkeypatch.setitem(scope, "get_accessible_agents", fake)


@pytest.mark.parametrize("agent,reach,expected", [
    # the reported case: the target is in reach and is not its owner's
    (OUTSIDER, [OUTSIDER, TARGET], (MATE_ID, [OUTSIDER])),
    # one owner: every agent in reach is exempt, so the rows are the same as before
    (SIBLING, [SIBLING, TARGET], (OWNER_ID, [SIBLING, TARGET])),
    # the admin role does not exempt an agent recorded to another owner, nor the system agent
    (ADMINS, [ADMINS, TARGET, ADMIN_TARGET, SYSTEM], (ADMIN_ID, [ADMINS, ADMIN_TARGET])),
    # a roster that misses the key's own agent never narrows it on itself
    (TARGET, [], (OWNER_ID, [TARGET])),
])
def test_the_fleet_helper_exempts_only_the_agents_the_keys_owner_is_the_recorded_owner_of(
        monkeypatch, agent, reach, expected):
    _roster(monkeypatch, reach)
    uid, exempt = helpers.viewer_own_rows(_key(agent))
    assert (uid, exempt and sorted(exempt)) == (expected[0], sorted(expected[1]))


@pytest.mark.parametrize("principal", [
    _p("admin", scope="system"), _p("admin", scope="ops"), _p("owner", scope="connector", connector_agent=TARGET),
], ids=["system", "ops", "connector"])
def test_the_fleet_helper_does_not_narrow_a_key_that_is_no_agents_key(monkeypatch, principal):
    _roster(monkeypatch, [TARGET])
    assert helpers.viewer_own_rows(principal) == (None, None)


def test_a_roster_that_cannot_be_read_narrows_an_agents_key_to_its_own_agent(monkeypatch, caplog):
    """The fleet helper reads the roster for an agent's key, which the fleet
    lists did not do before (an agent key's reach comes from the database).
    A roster that cannot be read is the lower tier: the owner's rows, exempt
    only on the key's own agent; never the full view, never a 500."""
    def unreadable(user):
        raise RuntimeError("roster unreadable")
    _set_roster(monkeypatch, unreadable)
    with caplog.at_level(logging.WARNING):
        assert helpers.viewer_own_rows(_key(OUTSIDER)) == (MATE_ID, [OUTSIDER])
        assert helpers.viewer_own_rows(_key(TARGET)) == (OWNER_ID, [TARGET])
    assert "roster" in caplog.text
    monkeypatch.setattr(executions, "accessible_agent_names", lambda u: [OUTSIDER, TARGET])
    seen = []
    monkeypatch.setattr(executions.db, "get_fleet_executions", lambda names, **kw: seen.append(kw) or [])
    run(executions.list_fleet_executions(None, None, 24, None, None, 50, 0, _key(OUTSIDER)))
    assert [(kw.get("own_rows_user_id"), kw.get("own_rows_exempt_agents")) for kw in seen] == [
        (MATE_ID, [OUTSIDER])]


def test_the_fleet_list_and_the_activity_timeline_pass_the_narrowing_to_the_query(monkeypatch):
    _roster(monkeypatch, [OUTSIDER, TARGET])
    monkeypatch.setattr(executions, "accessible_agent_names", lambda u: [OUTSIDER, TARGET])
    monkeypatch.setattr(helpers, "accessible_agent_names", lambda u: [OUTSIDER, TARGET])
    seen = []
    monkeypatch.setattr(executions.db, "get_fleet_executions", lambda names, **kw: seen.append(kw) or [])
    run(executions.list_fleet_executions(None, None, 24, None, None, 50, 0, _key(OUTSIDER)))
    monkeypatch.setattr(activities.db, "get_activities_in_range", lambda **kw: seen.append(kw) or [])
    run(activities.get_activity_timeline(None, None, None, 100, _key(OUTSIDER)))
    assert [(kw.get("own_rows_user_id"), kw.get("own_rows_exempt_agents")) for kw in seen] == [
        (MATE_ID, [OUTSIDER]), (MATE_ID, [OUTSIDER])]


# ---------------------------------------------------------------------------
# 11. Schedule reads: who created a schedule, and its webhook
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("caller,shown", [
    ("own key", True), ("same owner, may call", True), ("owner", True),
    ("owner only shared, may call", False), ("admin's agent, target is another owner's", False),
    ("shared person", False),
])
def test_the_schedule_view_names_the_creator_only_to_the_full_view(monkeypatch, caller, shown):
    monkeypatch.setattr(schedules, "person_or_capability_admits", lambda *a, **k: True)
    who = CALLERS[caller]()
    view = schedules._ScheduleView(TARGET, who)
    assert view.show_creator is shown
    someone_elses = SimpleNamespace(owner_id=OWNER_ID if who.id != OWNER_ID else MATE_ID,
                                    deliver_to_workspace_email=None)
    assert schedules._can_manage_webhook(someone_elses, TARGET, who, viewer_tier=view.tier) is shown


# ---------------------------------------------------------------------------
# 12-14. The system agent, lookups that fail, and inputs that say nothing
# ---------------------------------------------------------------------------

def test_no_agents_key_gets_the_full_view_of_the_system_agent(stopped_agent):
    key = _key(ADMINS)                       # the admin is its recorded owner, and it may call it
    assert dep.agent_viewer_tier(key, SYSTEM) == dep.VIEWER_SHARE
    assert _answer("GET logs", key, SYSTEM) == "refused"


def test_a_key_of_the_same_owner_that_cannot_reach_the_target_is_share_tier():
    assert dep.agent_viewer_tier(_key(STRANGER), TARGET) == dep.VIEWER_SHARE


def _boom(*a, **k):
    raise RuntimeError("db down")


@pytest.mark.parametrize("broken", ["get_agent_owner", "is_agent_permitted"])
def test_a_lookup_that_fails_reads_as_share_tier(monkeypatch, stopped_agent, files_world, broken):
    """Never the full view, and never a 500: the caller is told what a shared
    person is told. The owner lookup raises through to the rule's own guard;
    the permission lookup is already read as "no edge" one level down."""
    monkeypatch.setattr(dep.db, broken, _boom)
    assert dep.agent_viewer_tier(_key(SIBLING), TARGET) == dep.VIEWER_SHARE
    assert dep.viewer_row_scope(_key(SIBLING), TARGET) == OWNER_ID
    assert _answer("GET chat/history", _key(SIBLING)) == "refused"
    assert files_service._caller_tier(_key(SIBLING), TARGET) == policy.SHARE


@pytest.mark.parametrize("target", ["no-such-agent", "", None])
def test_a_target_with_no_owner_record_or_no_name_is_share_tier(target):
    key = _key(SIBLING)
    assert dep.agent_viewer_tier(key, target) == dep.VIEWER_SHARE
    assert dep.viewer_row_scope(key, target) == OWNER_ID
    assert dep.agent_key_is_share_viewer(key, target) is True


@pytest.mark.parametrize("username", [None, "", 0])
def test_a_key_whose_owner_has_no_username_is_share_tier(monkeypatch, username):
    """`None == None` must never read as "the owner owns it": an owner record
    that names nobody and a key that names nobody are not the same person."""
    monkeypatch.setattr(dep.db, "get_agent_owner", lambda name: {"owner_username": username, "is_system": False})
    key = _key(SIBLING)
    key.username = username
    assert dep.agent_viewer_tier(key, TARGET) == dep.VIEWER_SHARE


def test_a_principal_with_no_username_at_all_is_share_tier():
    key = _key(SIBLING)
    del key.username
    assert dep.agent_viewer_tier(key, TARGET) == dep.VIEWER_SHARE


# ---------------------------------------------------------------------------
# 15. The Files tier follows the same rule, and share is never wider than key
# ---------------------------------------------------------------------------

@pytest.fixture
def files_world(monkeypatch):
    """No turn is running on any agent, so `restricted_agent_turn` (ent#926)
    answers False for real and the rows below are decided by the #1844 line."""
    assert RUNNING == []


@pytest.mark.parametrize("agent,target,tier", [
    (OUTSIDER, TARGET, policy.SHARE),        # its owner is only shared on the target
    (ADMINS, TARGET, policy.SHARE),          # the admin role does not count
    (ADMINS, SYSTEM, policy.SHARE),
    (SIBLING, TARGET, policy.KEY),           # same owner, may call: as before
    (TARGET, TARGET, policy.KEY),            # its own agent
    (PARENT, CHILD, policy.KEY),             # the agent it spawned
])
def test_the_files_tier_of_an_agent_key(files_world, agent, target, tier):
    assert files_service._caller_tier(_key(agent), target) == tier


def test_the_files_tier_of_the_other_callers_is_unchanged(files_world):
    assert files_service._caller_tier(_p("owner"), TARGET) == policy.OWNER
    assert files_service._caller_tier(_p("teammate"), TARGET) == policy.SHARE
    assert files_service._caller_tier(_p("admin", scope="system"), TARGET) == policy.KEY


PATHS = [
    "", "/", policy.HOME, f"{policy.HOME}/notes.md", f"{policy.HOME}/CLAUDE.md", f"{policy.HOME}/.env",
    f"{policy.HOME}/.mcp.json", f"{policy.HOME}/.claude/settings.json", f"{policy.HOME}/.claude/skills/x/SKILL.md",
    f"{policy.HOME}/.claude/projects/p/c.jsonl", f"{policy.HOME}/.claude/history.jsonl",
    f"{policy.HOME}/.codex/sessions/s.jsonl", f"{policy.HOME}/.gemini/tmp/x/chats/c.json",
    f"{policy.HOME}/.trinity/pipelines/p.yaml", f"{policy.HOME}/scripts/run.sh", f"{policy.HOME}/.ssh/id_rsa",
    f"{policy.HOME}/shared-out/report.pdf", f"{policy.HOME}/.hidden/file", f"{policy.HOME}/data/rows.csv",
]


@pytest.mark.parametrize("verb", policy.VERBS)
@pytest.mark.parametrize("path", PATHS)
def test_the_share_tier_is_never_wider_than_the_key_tier(verb, path):
    """So rating a key at the share tier can only take something away."""
    if policy.decide(policy.SHARE, verb, path).allowed:
        assert policy.decide(policy.KEY, verb, path).allowed, (verb, path)


def test_the_two_tiers_do_differ_so_the_rule_above_is_not_vacuous():
    hidden_folder = f"{policy.HOME}/.claude"
    assert policy.decide(policy.KEY, policy.LIST, hidden_folder).allowed
    assert not policy.decide(policy.SHARE, policy.LIST, hidden_folder).allowed
    skill = f"{policy.HOME}/.claude/skills/x/SKILL.md"
    assert policy.decide(policy.KEY, policy.WRITE, skill).allowed
    assert not policy.decide(policy.SHARE, policy.WRITE, skill).allowed


# ---------------------------------------------------------------------------
# A session read by id: the person it belongs to, or an admin PERSON
# ---------------------------------------------------------------------------

def _session_of(uid, agent=TARGET):
    return SimpleNamespace(id="s1", agent_name=agent, user_id=uid, model_dump=lambda: {"id": "s1"})


@pytest.fixture
def chat_session(monkeypatch):
    monkeypatch.setattr(chat, "get_agent_container", lambda n: SimpleNamespace(status="running"))
    monkeypatch.setattr(chat.db, "get_chat_session", lambda sid, **_kw: _session_of(MATE_ID))
    monkeypatch.setattr(chat.db, "get_chat_messages", lambda sid, limit=100, **_kw: [])
    monkeypatch.setattr(chat.db, "close_chat_session", lambda sid: True)


def _session_read(who):
    return run(chat.get_chat_session_detail("s1", 100, TARGET, who))


def _refused(call):
    with pytest.raises(HTTPException) as exc:
        call()
    return exc.value.status_code, exc.value.detail


def test_an_admins_agent_key_does_not_read_another_persons_chat_session_by_id(chat_session):
    """An agent's key carries its owner's role; an admin gate is never
    agent-callable (Invariant #8). It needed only the session's id."""
    assert _refused(lambda: _session_read(_key(ADMINS))) == (403, "You don't have access to this session")
    assert _refused(lambda: run(chat.close_chat_session("s1", TARGET, _key(ADMINS)))) == (
        403, "You don't have access to this session")


@pytest.mark.parametrize("who", [_p("admin"), _p("admin", scope="user"), _p("admin", scope="system"),
                                 _p("teammate"), _key(OUTSIDER)],
                         ids=["admin person", "admin's own key", "system key", "the session's person",
                              "the session person's own agent"])
def test_the_person_the_session_belongs_to_and_an_admin_person_still_read_it(chat_session, who):
    assert _session_read(who)["session"] == {"id": "s1"}


def test_another_person_is_refused_the_session_as_before(chat_session):
    assert _refused(lambda: _session_read(_p("owner")))[0] == 403


@pytest.fixture
def voice_session(monkeypatch):
    monkeypatch.setattr(voice.voice_service, "get_session", AsyncMock(return_value=_session_of(MATE_ID)))
    monkeypatch.setattr(voice.db, "get_agent_canvas", lambda name, cid: None)


def test_an_admins_agent_key_does_not_read_another_persons_voice_session(voice_session):
    assert _refused(lambda: run(voice.get_voice_panel("v1", TARGET, _key(ADMINS)))) == (
        403, "Not authorized for this voice session")


@pytest.mark.parametrize("who", [_p("admin"), _p("teammate")], ids=["admin person", "the session's person"])
def test_the_voice_panel_is_still_open_to_its_person_and_an_admin_person(voice_session, who):
    assert run(voice.get_voice_panel("v1", TARGET, who)) == voice.canvas_service.empty_canvas(TARGET)


@pytest.mark.parametrize("principal,passes", [
    (_p("teammate"), True),                                  # their own
    (_p("admin"), True),                                     # an admin person
    (_p("admin", scope="user"), True),                       # an admin's own key
    (_p("admin", scope="system"), True),                     # the system key
    (_key(ADMINS), False),                                   # an agent's key, by its owner's role
    (_p("owner"), False),                                    # another person
    (SimpleNamespace(id=ADMIN_ID, role="admin"), True),      # a bare admin stand-in with no agent name
], ids=["own", "admin", "admin user key", "system", "admin's agent", "another person", "bare admin"])
def test_the_session_gate_itself(principal, passes):
    if passes:
        assert dep.assert_owns_or_admin(principal, MATE_ID) is None
    else:
        with pytest.raises(HTTPException) as exc:
            dep.assert_owns_or_admin(principal, MATE_ID)
        assert exc.value.status_code == 403
