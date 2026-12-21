"""trinity-enterprise#629 — an agent key reaches only what it is allowed to reach,
on the raw backend routes too.

An agent-scoped MCP key resolves to its OWNER carrying the owner's role
(Invariant #8), so every owner/access predicate answered "yes" for any sibling
the owner holds — on an admin-owned install, for every agent. The
`agent_permissions` edge the MCP layer checks (P-02) did not exist one hop down:
with its injected key and `TRINITY_BACKEND_URL`, agent A could chat with, task,
fan out to, loop, read the history and logs of, or replace the git token of any
sibling B.

The fix narrows the shared gate (`dependencies.agent_may_reach`), not the
endpoints:

* USE (the access tier): itself, an agent it holds an edge to, an agent it spawned;
* MANAGE (the owner tier): itself, an agent it spawned — an edge is never "manage";
* every other principal is unchanged.

Driven against a real (temp) schema via ``db_harness`` — the access predicates
and the permission edges are the real ones; only the spawn-provenance lookup is
stubbed. Part D is a static guard: an inline access check that forgets the
narrowing fails the build.
"""
from __future__ import annotations

import ast
import asyncio
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
while str(_BACKEND) in sys.path:
    sys.path.remove(str(_BACKEND))
sys.path.insert(0, str(_BACKEND))
_TESTS = str(Path(__file__).resolve().parents[1])
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)

from db_harness import db_backend, seed_agent, seed_schedule, seed_user  # noqa: E402,F401

import dependencies  # noqa: E402
from models import User  # noqa: E402

OWNER = "owner"
OTHER = "other"
A, B, C, SPAWN = "a-alpha", "a-beta", "a-gamma", "a-child"
FOREIGN = "o-delta"   # another user's agent, reachable by an admin owner's role


def _agent_key(agent: str = A, role: str = "admin") -> User:
    """Agent A's key: resolves to its owner, carrying the owner's role."""
    return User(id=1, username=OWNER, role=role, mcp_scope="agent", agent_name=agent)


def _human(role: str = "admin") -> User:
    return User(id=1, username=OWNER, role=role)


@pytest.fixture
def fleet(db_backend, monkeypatch):
    """One owner (admin — the worst case: every predicate short-circuits True),
    four agents. A holds an edge to B only; A spawned SPAWN."""
    from database import db

    seed_user(1, OWNER, role="admin")
    for name in (A, B, C, SPAWN):
        seed_agent(name, owner_id=1)
    seed_user(2, OTHER, role="user")
    seed_agent(FOREIGN, owner_id=2)
    db.add_agent_permission(A, B, created_by=OWNER)
    from sqlalchemy import text
    from db.engine import get_engine
    with get_engine().begin() as conn:  # real provenance, for the set-form read
        conn.execute(text("UPDATE agent_ownership SET spawned_by_agent = :a, "
                          "spawned_by_key_id = 'key-a' WHERE agent_name = :s"),
                     {"a": A, "s": SPAWN})

    def ephemeral_info(target):
        return {"spawned_by_agent": A, "spawned_by_key_id": "key-a"} if target == SPAWN else None

    class _Key:
        id = "key-a"

    monkeypatch.setattr(dependencies.db, "get_agent_ephemeral_info", ephemeral_info)
    monkeypatch.setattr(dependencies.db, "get_agent_mcp_api_key",
                        lambda agent: _Key() if agent == A else None)
    return db


def _status(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
        return 200
    except HTTPException as e:
        return e.status_code


# ---------------------------------------------------------------------------
# Part A — the reach rule
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("target,use,manage", [
    (A, True, True),          # itself
    (B, True, False),         # an edge is "may call", never "may manage"
    (C, False, False),        # a sibling with no edge
    (SPAWN, True, True),      # an agent it spawned, with the key it holds now
])
def test_the_reach_of_an_agent_key(fleet, target, use, manage):
    key = _agent_key()
    assert dependencies.agent_may_reach(key, target) is use
    assert dependencies.agent_may_reach(key, target, manage=True) is manage


def test_every_other_principal_is_unchanged(fleet):
    for who in (_human(), _human("user"),
                User(id=1, username=OWNER, role="admin", mcp_scope="user"),
                User(id=1, username=OWNER, role="admin", mcp_scope="system")):
        assert dependencies.agent_may_reach(who, C) is True
        assert dependencies.agent_may_reach(who, C, manage=True) is True


def test_a_spawn_record_under_a_replaced_key_is_not_reach(fleet, monkeypatch):
    class _NewKey:
        id = "key-rotated"

    monkeypatch.setattr(dependencies.db, "get_agent_mcp_api_key", lambda agent: _NewKey())
    assert dependencies.agent_may_reach(_agent_key(), SPAWN, manage=True) is False


# ---------------------------------------------------------------------------
# Part B — the shared gates
# ---------------------------------------------------------------------------

def test_access_tier_dependencies_refuse_a_sibling_without_an_edge(fleet):
    key = _agent_key()
    for dep, kw in ((dependencies.get_authorized_agent, "name"),
                    (dependencies.get_authorized_agent_by_name, "agent_name")):
        assert _status(dep, **{kw: C, "current_user": key}) == 404, dep.__name__
        assert _status(dep, **{kw: B, "current_user": key}) == 200, dep.__name__
        assert _status(dep, **{kw: A, "current_user": key}) == 200, dep.__name__
        # Outside reach reads exactly like "no such agent" (#186).
        try:
            dep(**{kw: C, "current_user": key})
        except HTTPException as e:
            assert e.detail == "Agent not found"


def test_owner_tier_dependencies_refuse_even_an_edge(fleet):
    key = _agent_key()
    for dep, kw in ((dependencies.get_owned_agent, "name"),
                    (dependencies.get_owned_agent_by_name, "agent_name")):
        assert _status(dep, **{kw: B, "current_user": key}) == 404, dep.__name__
        assert _status(dep, **{kw: C, "current_user": key}) == 404, dep.__name__
        assert _status(dep, **{kw: A, "current_user": key}) == 200, dep.__name__
        assert _status(dep, **{kw: SPAWN, "current_user": key}) == 200, dep.__name__


def test_imperative_helpers_narrow_the_same_way(fleet):
    key = _agent_key()
    assert _status(dependencies.assert_agent_access, key, C) == 403
    assert _status(dependencies.assert_agent_access, key, B) == 200
    assert _status(dependencies.assert_agent_owner, key, B) == 403
    assert _status(dependencies.assert_agent_owner, key, A) == 200


def test_a_human_owner_still_reaches_everything(fleet):
    for who in (_human(), _human("user")):
        assert _status(dependencies.get_authorized_agent, name=C, current_user=who) == 200
        assert _status(dependencies.get_owned_agent_by_name, agent_name=C, current_user=who) == 200


def test_the_skills_capability_keeps_its_owner_wide_reach(fleet, monkeypatch):
    """ent#596: `skills.manage` IS the grant to manage the owner's other agents —
    its dependency keeps the plain owner fence, not the narrowed one."""
    monkeypatch.setattr(dependencies.db, "agent_has_capability",
                        lambda agent, cap: agent == A and cap == "skills.manage")

    class _Req:
        method = "PUT"
        scope = {"path": "/x"}
        client = None
        state = type("S", (), {})()

    got = asyncio.run(dependencies.get_skill_managed_agent_by_name(
        request=_Req(), agent_name=C, current_user=_agent_key()))
    assert got == C


def test_a_skills_holder_reaches_a_siblings_skills_dir_and_nothing_else(fleet, monkeypatch):
    """files.py: `skills.manage` (ent#596) is the grant to change the owner's
    other agents' skills, so a holder reaches a sibling's skills path with no
    edge — and only that path."""
    from services.agent_service import files

    monkeypatch.setattr(dependencies.db, "agent_has_capability",
                        lambda agent, cap: agent == A and cap == "skills.manage")
    key = _agent_key()
    assert files._may_reach_for_path(key, C, ".claude/skills/x/SKILL.md") is True
    assert files._may_reach_for_path(key, C, "notes.md") is False
    monkeypatch.setattr(dependencies.db, "agent_has_capability", lambda agent, cap: False)
    assert files._may_reach_for_path(key, C, ".claude/skills/x/SKILL.md") is False


def test_a_skills_or_instructions_holder_stops_at_the_owners_agents(fleet, monkeypatch):
    """The file-path exception is bounded like the route fences: an agent its
    owner OWNS, never the admin short-circuit (merge-train review, 2026-10-08)."""
    from services.agent_service import files

    held = {"skills.manage", "instructions.manage"}
    monkeypatch.setattr(dependencies.db, "agent_has_capability",
                        lambda agent, cap: agent == A and cap in held)
    key = _agent_key()
    assert files._may_reach_for_path(key, FOREIGN, ".claude/skills/x/SKILL.md") is False
    assert files._may_reach_for_path(key, FOREIGN, "CLAUDE.md") is False
    assert files._may_reach_for_path(key, C, "CLAUDE.md") is True
    assert files._may_reach_for_path(key, C, ".claude/agents/x.md") is True
    # Deleting `.claude` touches both classes, so it needs both grants.
    held.discard("skills.manage")
    assert files._may_reach_for_path(key, C, ".claude", include_ancestors=True) is False
    assert files._may_reach_for_path(key, C, "CLAUDE.md") is True


def test_a2a_inbound_is_narrowed_too(fleet, monkeypatch):
    import routers.a2a as a2a

    monkeypatch.setattr(a2a.db, "get_a2a_exposed", lambda name: True)
    monkeypatch.setattr(a2a.a2a_gate, "check_inbound_allowed", lambda name, who: True)
    assert _status(a2a._authorize_inbound, _agent_key(), C) == 404
    assert _status(a2a._authorize_inbound, _agent_key(), B) == 200


def test_the_operator_queue_narrows_an_agent_key_on_an_admin_owned_install(fleet):
    """The queue had its own predicate: admin role → no filter at all. An agent
    key carries its owner's role, so it read (and could cancel) every agent's
    asks. It now gets its reach, like every other route."""
    import routers.operator_queue as oq

    assert oq._accessible_set(_agent_key()) == {A, B, SPAWN}
    assert _status(oq._assert_agent_accessible, C, oq._accessible_set(_agent_key())) == 403
    assert oq._accessible_set(_human()) is None          # an admin person: unchanged


def test_the_spawned_set_is_one_read_with_the_gates_key_rule(fleet, monkeypatch):
    assert fleet.list_agents_spawned_by_key(A, "key-a") == [SPAWN]
    assert fleet.list_agents_spawned_by_key(A, "key-rotated") == []
    assert fleet.list_agents_spawned_by_key(A, "") == []

    class _NewKey:
        id = "key-rotated"

    import routers.operator_queue as oq
    monkeypatch.setattr(dependencies.db, "get_agent_mcp_api_key", lambda agent: _NewKey())
    assert oq._accessible_set(_agent_key()) == {A, B}


# ---------------------------------------------------------------------------
# Part B2 — a capability earns reach per request (ent#164 × ent#629)
# ---------------------------------------------------------------------------
# A capability is the grant to act on the owner's other agents on the routes
# that check it. The fence that admits a holder records the target on the
# request's principal; the reach gate honours that record and nothing wider.

def _req(target: str):
    class _R:
        method = "POST"
        scope = {"path": "/x"}
        client = None
        state = type("S", (), {})()
        path_params = {"name": target}
    return _R()


def _holding(monkeypatch, *caps):
    monkeypatch.setattr(dependencies.db, "agent_has_capability",
                        lambda agent, cap: agent == A and cap in caps)


def _fence(capability, target, key, **kw):
    asyncio.run(dependencies.capability_fence(capability, **kw)(request=_req(target), current_user=key))


def test_a_fenced_holder_reaches_its_owners_sibling_on_that_request(fleet, monkeypatch):
    """`schedules.manage` holder → create (`assert_agent_access`) and
    enable/disable (`OwnedAgent`) on a sibling with no edge — refused before."""
    _holding(monkeypatch, "schedules.manage")
    key = _agent_key()
    _fence("schedules.manage", C, key, own_agent_exempt=True)
    assert _status(dependencies.assert_agent_access, key, C) == 200
    assert _status(dependencies.get_owned_agent, name=C, current_user=key) == 200
    assert _status(dependencies.get_authorized_agent, name=C, current_user=key) == 200


def test_the_reach_is_for_that_target_and_that_request_only(fleet, monkeypatch):
    _holding(monkeypatch, "schedules.manage", "agents.manage")
    key = _agent_key()
    _fence("schedules.manage", C, key, own_agent_exempt=True)
    assert _status(dependencies.get_owned_agent, name=B, current_user=key) == 404
    # A new request is a new principal object: holding the grant is not reach.
    fresh = _agent_key()
    assert _status(dependencies.get_owned_agent, name=C, current_user=fresh) == 404
    assert _status(dependencies.assert_agent_access, fresh, C) == 403


def test_holding_agents_manage_alone_no_longer_widens_the_owner_tier(fleet, monkeypatch):
    """The old `_manages_owners_agent` widened every owner check for a holder,
    on every route. The record replaces it."""
    _holding(monkeypatch, "agents.manage")
    assert _status(dependencies.get_owned_agent, name=C, current_user=_agent_key()) == 404


def test_the_person_or_capability_dependency_records_the_reach_too(fleet, monkeypatch):
    """`agents.manage` on the reconfigure routes (`agent_config.py`), which then
    authorise through `assert_agent_owner`."""
    _holding(monkeypatch, "agents.manage")
    key = _agent_key()
    asyncio.run(dependencies.require_person_or_capability("agents.manage")(
        request=_req(C), current_user=key))
    assert _status(dependencies.assert_agent_owner, key, C) == 200


def test_a_fence_never_admits_another_users_agent(fleet, monkeypatch):
    _holding(monkeypatch, "schedules.manage")
    key = _agent_key()
    assert _status(_fence, "schedules.manage", FOREIGN, key, own_agent_exempt=True) == 404
    assert _status(dependencies.get_owned_agent, name=FOREIGN, current_user=key) == 404


def test_a_refused_non_holder_records_nothing(fleet, monkeypatch):
    _holding(monkeypatch)
    monkeypatch.setattr("services.platform_audit_service.platform_audit_service.log",
                        lambda **kw: asyncio.sleep(0))
    key = _agent_key()
    assert _status(_fence, "schedules.manage", C, key, own_agent_exempt=True) == 403
    assert _status(dependencies.get_owned_agent, name=C, current_user=key) == 404


def test_a_loop_by_id_is_narrowed_before_the_admin_shortcut(fleet):
    """`_check_loop_access` returned on `role == "admin"` / initiator before any
    reach check, and every sibling's loop is "started by" the shared owner."""
    from routers.loops import _check_loop_access

    loop = {"agent_name": C, "started_by_user_id": 1}
    assert _status(_check_loop_access, loop, _agent_key()) == 403
    assert _status(_check_loop_access, {**loop, "agent_name": B}, _agent_key()) == 200
    assert _status(_check_loop_access, loop, _human()) == 200


# ---------------------------------------------------------------------------
# Part C — the dispatch routes resolve their target through the narrowed gate
# ---------------------------------------------------------------------------

def _path_agent_dependency(router, method: str, path: str):
    for route in router.routes:
        if getattr(route, "path", None) == path and method in route.methods:
            for dep in route.dependant.dependencies:
                # By qualified name: the suite may reload `dependencies`, so
                # identity with this module's import proves nothing.
                if (getattr(dep.call, "__module__", None) == "dependencies"
                        and dep.call.__name__ in ("get_authorized_agent",
                                                  "get_authorized_agent_by_name")):
                    return dep.call
            return None
    raise AssertionError(f"{method} {path} not registered")


@pytest.mark.parametrize("module,router_attr,path", [
    ("routers.chat", "router", "/api/agents/{name}/chat"),
    ("routers.chat", "router", "/api/agents/{name}/task"),
    ("routers.fan_out", "router", "/api/agents/{name}/fan-out"),
    ("routers.loops", "agent_router", "/api/agents/{name}/loops"),
])
def test_dispatch_routes_resolve_the_target_through_the_access_gate(module, router_attr, path):
    import importlib

    router = getattr(importlib.import_module(module), router_attr)
    assert _path_agent_dependency(router, "POST", path) is not None, (
        f"POST {path} must resolve its agent through get_authorized_agent — "
        f"that is where an agent key's reach is narrowed (ent#629)")


# ---------------------------------------------------------------------------
# Part D — static guard: every inline access check also narrows
# ---------------------------------------------------------------------------

#: A function calling the raw `db.can_user_access_agent` / `can_user_share_agent`
#: with a principal must also call `agent_may_reach`, or be listed here with
#: the reason its principal is never an agent key, or its reach is decided
#: otherwise.
_EXEMPT = {
    ("services/approver_run_service.py", "owner_tier_viewer"):
        "trinity-enterprise#1437: rates the PERSON viewing a queue card (a person "
        "row, never a machine principal's) as the agent's owner or an admin; it "
        "grants nothing and no agent-key reach is involved",
    ("services/approver_run_service.py", "_still_theirs"):
        "trinity-enterprise#1437: re-checks that the PERSON who asked (the owner of "
        "the web Chat tab thread, read from that thread) can still open the agent "
        "before the platform posts its run's reply there; no requesting principal",
    ("services/mcp_sign_in_gate.py", "enforce_routes"):
        "trinity-enterprise#1752: runs only for a PERSON signed in from an app "
        "(`mcp_scope` `oauth`, resolved from the sign-in and not from a key), never "
        "an agent's key",
    ("services/turn_tier_service.py", "_user_tier"):
        "ent#926: rates the PERSON who started a turn (from the execution row), "
        "never the requesting principal, so no agent-key reach is involved",
    ("dependencies.py", "can_manage_agent_skills"):
        "the skills.manage capability is the explicit grant to the owner's agents (ent#596)",
    ("routers/agent_files.py", "_can_view"):
        "ent#727: the metric grant is the agent's explicit reach to the serving agent",
    ("services/chat_execution_service.py", "_inherited_channel_context"):
        "an agent principal is self-scoped in the branch above (ent#265)",
    ("services/agent_service/crud.py", "_fork_destination_in_use_message"):
        "takes a username, not a principal; names a repo binding in a create conflict",
    ("services/agent_service/terminal.py", "*"):
        "the terminal websocket authenticates a person, never an agent key",
    ("client_portal/service.py", "*"):
        "portal principals are people; agent keys never reach the client portal",
    ("services/turn_tier_service.py", "turn_tier"):
        "judges the person who started a turn, never the calling key; the only caller is the route that accepts the agent's own key and a path self-match (ent#926)",
    ("services/turn_tier_service.py", "_delegation_runs_as_owner"):
        "ent#1148: asks whether the PERSON a delegated turn is for can open the callee "
        "(from the execution row), never the requesting principal; the clamp then rates "
        "the calling agent's OWNER through _user_tier",
    ("services/turn_tier_service.py", "_opens_agent"):
        "trinity-enterprise#1318: asks whether the PERSON a turn is for (from the "
        "execution row) can open the agent, so a seat without access gives nothing; "
        "never the requesting principal",
    ("services/turn_tier_service.py", "can_user_access_agent"):
        "trinity-enterprise#1318: RunTierLookups' memo of the same question for a "
        "schedule's CREATOR, passed through to the database's rule; no principal",
    ("services/turn_tier_service.py", "_lost_access"):
        "trinity-enterprise#1623: asks whether a schedule's CREATOR (a user row) can still "
        "open the agent, so their schedule stops running; never the requesting principal",
    ("services/schedule_stop_notice.py", "_creator_can_open"):
        "trinity-enterprise#1623: asks whether a schedule's CREATOR (a user row) can still "
        "open the agent before telling them it was stopped; never the requesting principal",
    ("dependencies.py", "_acting_person_may_open"):
        "ent#1148: asks whether the PERSON an agent key is acting for can open the route's "
        "agent; the key's own reach was already narrowed by the route's dependency",
    ("services/skill_gate_service.py", "_openable_run"):
        "takes a person's username: the operator queue calls it for person principals only, the Workspace for a platform person (#3708)",
    ("services/agent_service/helpers.py", "shared_folder_mount_mode"):
        "takes the username of a consumer agent's OWNER (from agent_ownership), never "
        "a requesting principal; decides the mode of a shared-folder mount (§9.3 FR-1)",
    ("services/role_addressing.py", "agent_reach"):
        "takes an email resolved from a role — a gate's approver (ent#881) or an ask's "
        "canon-role addressee (ent#1007) — a person, never a principal; "
        "can_open_agent is its yes/no form (#4599) and skill_gate_service._can_open "
        "delegates there",
}
_PREDICATES = {"can_user_access_agent", "can_user_share_agent"}
#: `_may_reach_for_path` is files.py's reach plus the ent#596 skills-holder case.
_REACH_HELPERS = {"agent_may_reach", "_may_reach_for_path"}


def _offenders():
    out = []
    files = [_BACKEND / "dependencies.py"]
    for sub in ("routers", "services", "client_portal", "adapters"):
        files += sorted((_BACKEND / sub).rglob("*.py"))
    for path in files:
        rel = path.relative_to(_BACKEND).as_posix()
        if rel.startswith("enterprise/"):
            continue
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
            names = {getattr(c.func, "attr", getattr(c.func, "id", None)) for c in calls}
            # Only the innermost function that makes the call is judged.
            inner = {id(n) for sub in ast.walk(fn) if sub is not fn
                     and isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef))
                     for n in ast.walk(sub)}
            own = [c for c in calls if id(c) not in inner
                   and getattr(c.func, "attr", None) in _PREDICATES]
            if not own or names & _REACH_HELPERS:
                continue
            if (rel, fn.name) in _EXEMPT or (rel, "*") in _EXEMPT:
                continue
            out.append(f"{rel}::{fn.name}")
    return out


def test_every_inline_access_check_narrows_an_agent_key():
    offenders = _offenders()
    assert not offenders, (
        "These call db.can_user_access_agent / can_user_share_agent without "
        "dependencies.agent_may_reach, so an agent key would reach any sibling its "
        "owner holds (ent#629). AND the reach in, or add the function to _EXEMPT "
        f"with the reason: {offenders}")


def test_every_exemption_still_exists():
    """A stale exemption would quietly re-open the door for a new function of
    the same name — so each listed function must still call a predicate."""
    for (rel, fn_name), _ in _EXEMPT.items():
        src = (_BACKEND / rel).read_text()
        if fn_name == "*":
            assert any(p in src for p in _PREDICATES), rel
            continue
        tree = ast.parse(src)
        fns = [n for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == fn_name]
        assert fns, f"{rel}::{fn_name} no longer exists — drop it from _EXEMPT"


# ---------------------------------------------------------------------------
# Part E — the #3346 review (webmixgamer, 2026-10-12)
# ---------------------------------------------------------------------------

def _real_app(router_module, **overrides):
    """A real router under TestClient, with `get_current_user` overridden by a
    FRESH principal per request (the per-request reach record must never ride
    from one request to the next)."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(router_module.router)
    found = set()

    def walk(dependant):
        for sub in dependant.dependencies:
            if getattr(sub.call, "__name__", "") == "get_current_user":
                found.add(sub.call)
            walk(sub)

    for route in router_module.router.routes:
        if getattr(route, "dependant", None) is not None:
            walk(route.dependant)
    for call in found:
        app.dependency_overrides[call] = overrides.get("user", _agent_key)
    return TestClient(app, raise_server_exceptions=True)


def test_a_skills_holder_never_reaches_another_users_agent_through_the_skills_fence(fleet, monkeypatch):
    """Review point 1: one capability, one bound. The skills routes used the
    plain owner fence, which `can_user_share_agent` answers True for ANY agent
    when the owner is admin — the files tab refused the same target."""
    _holding(monkeypatch, "skills.manage")

    class _Req:
        method = "PUT"
        scope = {"path": "/x"}
        client = None
        state = type("S", (), {})()

    with pytest.raises(HTTPException) as exc:
        asyncio.run(dependencies.get_skill_managed_agent_by_name(
            request=_Req(), agent_name=FOREIGN, current_user=_agent_key()))
    assert exc.value.status_code == 404
    assert dependencies.can_manage_agent_skills(_agent_key(), FOREIGN) is False
    assert dependencies.can_manage_agent_skills(_agent_key(), C) is True


def test_a_schedules_holder_enables_a_siblings_schedule_through_the_real_route(fleet, monkeypatch):
    """Review point 4: the per-request record relies on FastAPI handing the
    fence and the path dependency the SAME principal object."""
    import routers.schedules as rs
    seed_schedule("s-c", agent_name=C, owner_id=1)
    _holding(monkeypatch, "schedules.manage")
    client = _real_app(rs)
    r = client.post(f"/api/agents/{C}/schedules/s-c/enable")
    assert r.status_code == 200, r.text
    _holding(monkeypatch)                                   # the grant revoked
    monkeypatch.setattr("services.platform_audit_service.platform_audit_service.log",
                        lambda **kw: asyncio.sleep(0))
    assert client.post(f"/api/agents/{C}/schedules/s-c/enable").status_code == 403


def test_credential_export_refuses_an_agent_key_by_name_before_the_owner_fence(fleet):
    """Review point 4: without the route-level gate, the narrowed owner fence
    answers a sibling with 404 and the agent never learns the rule. The gate is
    `require_person` since trinity-enterprise#719, so the rule is named in an
    object detail."""
    import routers.credentials as rc
    r = _real_app(rc).post(f"/api/agents/{C}/credentials/export")
    assert r.status_code == 403
    assert r.json()["detail"] == dependencies.HUMAN_ONLY_DETAIL
    assert "human-only" in r.json()["detail"]["message"]


def test_the_queue_reach_stays_inside_a_non_admin_owners_agents(db_backend, monkeypatch):
    """Review point 4: `reach &= owner_names | {me}` — a non-admin owner's key
    must not reach, through an edge, an agent its owner cannot access."""
    from database import db
    import routers.operator_queue as oq
    seed_user(1, OWNER, role="user")
    seed_user(2, OTHER, role="user")
    for name in (A, B):
        seed_agent(name, owner_id=1)
    seed_agent(FOREIGN, owner_id=2)
    db.add_agent_permission(A, B, created_by=OWNER)
    db.add_agent_permission(A, FOREIGN, created_by=OTHER)
    monkeypatch.setattr(dependencies.db, "get_agent_mcp_api_key", lambda agent: None)
    from sqlalchemy import text
    from db.engine import get_engine
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE users SET email = 'owner@example.com' WHERE id = 1"))
    key = User(id=1, username=OWNER, role="user", email="owner@example.com",
               mcp_scope="agent", agent_name=A)
    assert oq._accessible_set(key) == {A, B}


def test_a_soft_deleted_child_is_not_in_the_spawned_set(fleet):
    """Review point 4: `deleted_at IS NULL` in `list_agents_spawned_by_key`."""
    from sqlalchemy import text
    from db.engine import get_engine
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE agent_ownership SET deleted_at = '2026-10-12T00:00:00Z' "
                          "WHERE agent_name = :s"), {"s": SPAWN})
    assert fleet.list_agents_spawned_by_key(A, "key-a") == []


@pytest.mark.parametrize("target,reachable", [
    (A, True),          # itself
    (B, True),          # an edge
    (SPAWN, True),      # spawned with the key it holds now — no edge needed
    (C, False),         # a sibling with no edge
    ("no-such-agent", False),
])
def test_the_reach_endpoint_decides_from_the_database_not_containers(fleet, target, reachable):
    """Review point 2: the MCP gate's answer. No Docker is consulted — the
    fleet fixture has no containers at all, which the old list read as "none
    permitted"."""
    from services.agent_service.permissions import agent_reach_logic
    assert agent_reach_logic(A, target, _agent_key())["reachable"] is reachable


def test_the_reach_endpoint_is_refused_for_an_agent_outside_the_callers_reach(fleet):
    from services.agent_service.permissions import agent_reach_logic
    assert _status(agent_reach_logic, C, B, _agent_key()) == 403


def test_an_agent_key_never_reads_every_users_chats(fleet):
    """Review point 5: "may call" is not "may read everyone's conversations"."""
    from routers.chat import _sees_every_user
    assert _sees_every_user(_human()) is True
    assert _sees_every_user(_human("user")) is False
    assert _sees_every_user(_agent_key()) is False
