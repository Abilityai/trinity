"""`agents.restart`: an agent restarts an agent it may call onto the current base image.

A capability (ent#596 shape) an instance admin grants to a named agent. With it
an agent key may restart ITSELF or an agent it holds an `agent_permissions`
edge to (owner-bound, like every capability), through
`POST /api/agents/{name}/restart`. Never the system agent (its own route,
#1816), never an ephemeral agent. The route can be asked for a read only
(`dry_run`) and to refuse unless the agent is stale (`only_if_stale`) or idle
(`if_idle`), so a caller that is not a person is told "no" by the platform.

The fences are read off FastAPI's own dependant graph and the handler is driven
with its seams faked: no Docker, no Redis.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from db.capability_grants import CAPABILITIES, CAPABILITY_AGENTS_RESTART

pytestmark = pytest.mark.unit

STEWARD, PEER, STRANGER = "steward", "worker", "unrelated"


def _principal(scope, agent=None, role="admin"):
    return SimpleNamespace(id=1, username="owner", email="o@example.com", role=role,
                           mcp_scope=scope, agent_name=agent, connector_agent=None,
                           mcp_key_id="key-1" if scope else None)


def _request(name):
    return SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), method="POST",
                           scope={"path": f"/api/agents/{name}/restart"},
                           state=SimpleNamespace(request_id="r1"), path_params={"agent_name": name})


@pytest.fixture
def world(monkeypatch):
    """Grants, edges and ownership the test owns; the service's Docker/Redis seams faked."""
    from database import db
    from routers import agents as agents_router
    from services.agent_service import restart as svc

    grants = {STEWARD: {CAPABILITY_AGENTS_RESTART}}
    edges = {(STEWARD, PEER)}
    monkeypatch.setattr(db, "agent_has_capability", lambda a, c: c in grants.get(a, set()))
    monkeypatch.setattr(db, "is_agent_permitted", lambda a, t: (a, t) in edges)
    monkeypatch.setattr(db, "get_agent_owner", lambda a: {"owner_username": "owner"})
    monkeypatch.setattr(db, "get_agent_ephemeral_info",
                        lambda a: {"is_ephemeral": a == "ghost", "spawned_by_agent": None,
                                   "spawned_by_key_id": None})
    monkeypatch.setattr(db, "is_system_agent", lambda a: a == "trinity-system")

    calls = {"restart": [], "scheduled": [], "scheduled_kw": []}
    reading = {"agent": PEER, "status": "running",
               "image": {"state": "drift", "running_id": "aaa", "current_id": "bbb", "reference": "base:latest"},
               "executions": {"running": 0, "queued": 0}, "changes_outside_home": [], "changes_truncated": False}

    async def preflight(name):
        return dict(reading, agent=name)

    async def restart_internal(name):
        calls["restart"].append(name)
        return {"recreated": True, "recreate_reason": "image_drift"}

    async def read_image(container, name):
        return {"state": "match", "running_id": "bbb", "current_id": "bbb", "reference": "base:latest"}

    class _Lock:
        def __init__(self, *a, **k): pass
        def acquire(self): return True
        def release_if_owned(self): pass

    monkeypatch.setattr(svc, "preflight", preflight)
    monkeypatch.setattr(svc, "read_image", read_image)
    monkeypatch.setattr(svc, "get_agent_container", lambda name: SimpleNamespace(status="running", attrs={}))
    monkeypatch.setattr(svc, "SingleFlightLock", _Lock)
    monkeypatch.setattr(svc, "get_breaker_redis", lambda: None)
    import services.agent_service.lifecycle as lifecycle
    monkeypatch.setattr(lifecycle, "restart_agent_internal", restart_internal)
    monkeypatch.setattr(svc, "schedule_restart",
                        lambda name, delay=3, **kw: (calls["scheduled"].append(name), calls["scheduled_kw"].append(kw)))

    log = AsyncMock(return_value="evt")
    monkeypatch.setattr(agents_router.platform_audit_service, "log", log)
    monkeypatch.setattr(agents_router, "manager", None, raising=False)
    monkeypatch.setattr(agents_router, "filtered_manager", None, raising=False)
    return SimpleNamespace(grants=grants, edges=edges, calls=calls, reading=reading, audit=log)


def _route():
    from routers import agents as agents_router
    for r in agents_router.router.routes:
        if getattr(r, "path", "") == "/api/agents/{agent_name}/restart" and "POST" in (r.methods or ()):
            return r
    raise AssertionError("POST /api/agents/{agent_name}/restart is not registered")


def _deps(route):
    seen, stack = set(), list(route.dependant.dependencies)
    while stack:
        d = stack.pop()
        seen.add(getattr(d.call, "__name__", repr(d.call)))
        stack.extend(d.dependencies)
    return seen


def _call(principal, name, **q):
    from routers import agents as agents_router
    params = dict(dry_run=False, only_if_stale=False, if_idle=False)
    params.update(q)
    return asyncio.run(agents_router.restart_agent_endpoint(
        agent_name=name, request=_request(name), current_user=principal, **params))


# --- the closed set and the refusal --------------------------------------------------------------

def test_agents_restart_is_in_the_closed_set():
    assert CAPABILITY_AGENTS_RESTART == "agents.restart"
    assert CAPABILITY_AGENTS_RESTART in CAPABILITIES


def test_a_non_holder_gets_a_named_refusal(world):
    import dependencies
    code, message = dependencies.capability_refusal(_principal("agent", PEER), CAPABILITY_AGENTS_RESTART)
    assert code == "agent_restart_not_permitted"
    assert "title includes 'agents.restart'" in message
    assert dependencies.capability_refusal(_principal("agent", STEWARD), CAPABILITY_AGENTS_RESTART) is None
    assert dependencies.capability_refusal(_principal(None), CAPABILITY_AGENTS_RESTART) is None
    code, _ = dependencies.capability_refusal(_principal("connector"), CAPABILITY_AGENTS_RESTART)
    assert code == "agent_restart_not_permitted"


def test_the_route_is_fenced_by_the_capability_and_the_access_tier():
    deps = _deps(_route())
    assert "capability_fence_agents_restart" in deps
    assert "get_authorized_agent_by_name" in deps


# --- reach: the capability never widens reach past self and edges -------------------------------

def test_edge_reach_ignores_per_request_capability_admission(world):
    import dependencies
    p = _principal("agent", STEWARD)
    p._capability_reach = {STRANGER}          # what capability_fence records for any owned target
    assert dependencies.agent_may_reach(p, STRANGER) is True     # the general predicate is widened...
    assert dependencies.agent_edge_reach(p, STRANGER) is False   # ...this one is not
    assert dependencies.agent_edge_reach(p, PEER) is True
    assert dependencies.agent_edge_reach(p, STEWARD) is True
    assert dependencies.agent_edge_reach(_principal(None), STRANGER) is True


def test_holder_without_an_edge_gets_the_uniform_404(world):
    with pytest.raises(HTTPException) as e:
        _call(_principal("agent", STEWARD), STRANGER)
    assert e.value.status_code == 404
    assert world.calls["restart"] == []


# --- protected targets -------------------------------------------------------------------------

@pytest.mark.parametrize("target,code", [("trinity-system", "system_agent_not_restartable"),
                                         ("ghost", "ephemeral_agent_not_restartable")])
def test_protected_targets_are_refused_for_everyone(world, target, code):
    world.edges.add((STEWARD, target))
    for principal in (_principal("agent", STEWARD), _principal(None)):
        with pytest.raises(HTTPException) as e:
            _call(principal, target)
        assert e.value.status_code == 403 and e.value.detail["code"] == code
    assert world.calls["restart"] == []


# --- dry run, conditions, the restart ------------------------------------------------------------

def test_dry_run_reads_and_changes_nothing(world):
    out = _call(_principal("agent", STEWARD), PEER, dry_run=True)
    assert out["dry_run"] is True and out["image"]["state"] == "drift"
    assert out["executions"] == {"running": 0, "queued": 0}
    assert world.calls["restart"] == [] and world.calls["scheduled"] == []


def test_restart_by_a_holder_over_an_edge_restarts_and_reads_back(world):
    out = _call(_principal("agent", STEWARD), PEER, only_if_stale=True, if_idle=True)
    assert world.calls["restart"] == [PEER]
    assert out["restarted"] is True and out["recreated"] is True
    assert out["image_before"]["running_id"] == "aaa" and out["image_after"]["state"] == "match"
    actions = [c.kwargs.get("event_action") for c in world.audit.call_args_list]
    assert "restart" in actions


@pytest.mark.parametrize("change,flag,code", [
    ({"image": {"state": "match"}}, "only_if_stale", "not_stale"),
    ({"image": {"state": "unknown"}}, "only_if_stale", "staleness_unknown"),
    ({"executions": {"running": 1, "queued": 0}}, "if_idle", "agent_busy"),
    ({"executions": {"running": 0, "queued": 2}}, "if_idle", "agent_busy"),
    ({"executions": {"running": None, "queued": 0}}, "if_idle", "busy_unknown"),
])
def test_conditions_that_are_not_proven_refuse(world, change, flag, code):
    world.reading.update(change)
    with pytest.raises(HTTPException) as e:
        _call(_principal("agent", STEWARD), PEER, **{flag: True})
    assert e.value.status_code == 409 and e.value.detail["code"] == code
    assert world.calls["restart"] == []


def test_conditions_not_asked_for_do_not_refuse(world):
    world.reading.update({"image": {"state": "match"}, "executions": {"running": 3, "queued": 1}})
    _call(_principal(None), PEER)
    assert world.calls["restart"] == [PEER]


def test_self_restart_is_scheduled_after_the_response(world):
    out = _call(_principal("agent", STEWARD), STEWARD, only_if_stale=True)
    assert out["scheduled"] is True
    assert world.calls["scheduled"] == [STEWARD] and world.calls["restart"] == []


def test_self_restart_carries_only_if_stale_to_the_scheduled_stop(world):
    _call(_principal("agent", STEWARD), STEWARD, only_if_stale=True)
    assert world.calls["scheduled_kw"] == [{"only_if_stale": True}]


def test_scheduled_self_restart_rechecks_staleness_before_the_stop(monkeypatch):
    """The scheduled restart re-reads the condition itself: an agent moved onto the current image between the
    response and the stop is left alone (refused not_stale), not recreated."""
    from services.agent_service import restart as svc

    seen = []

    async def fake_restart(name, *, only_if_stale=False, if_idle=False):
        seen.append((name, only_if_stale, if_idle))
        raise svc.AgentRestartRefused("not_stale", "already current", 409)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(svc, "restart", fake_restart)
    monkeypatch.setattr(svc.asyncio, "sleep", no_sleep)
    asyncio.run(svc._restart_later(STEWARD, 0, only_if_stale=True))
    assert seen == [(STEWARD, True, False)]


def test_self_restart_still_honours_only_if_stale(world):
    world.reading.update({"image": {"state": "match"}})
    with pytest.raises(HTTPException) as e:
        _call(_principal("agent", STEWARD), STEWARD, only_if_stale=True)
    assert e.value.detail["code"] == "not_stale"
    assert world.calls["scheduled"] == []


# --- the service's own reads --------------------------------------------------------------------

def test_changes_outside_home_drop_the_workspace_and_name_the_kind():
    from services.agent_service import restart as svc

    container = SimpleNamespace(diff=lambda: [
        {"Path": "/home/developer", "Kind": 0},
        {"Path": "/home/developer/x.txt", "Kind": 1},
        {"Path": "/config", "Kind": 1},
        {"Path": "/usr/local/bin/tool", "Kind": 1},
        {"Path": "/etc/hosts.bak", "Kind": 2},
        {"Path": "/home/developerx", "Kind": 1},
    ])
    out = asyncio.run(svc.read_changes_outside_home(container))
    assert out["changes"] == [
        {"path": "/config", "kind": "added"},
        {"path": "/etc/hosts.bak", "kind": "deleted"},
        {"path": "/home/developerx", "kind": "added"},
        {"path": "/usr/local/bin/tool", "kind": "added"},
    ]
    assert out["truncated"] is False


def test_an_unreadable_diff_is_none_not_empty():
    from services.agent_service import restart as svc

    def boom():
        raise RuntimeError("docker down")
    out = asyncio.run(svc.read_changes_outside_home(SimpleNamespace(diff=boom)))
    assert out["changes"] is None


def test_an_unreadable_durability_answer_is_refused(monkeypatch):
    from database import db
    from services.agent_service import restart as svc
    monkeypatch.setattr(db, "is_system_agent", lambda a: False)
    monkeypatch.setattr(db, "get_agent_ephemeral_info", lambda a: None)
    with pytest.raises(svc.AgentRestartRefused) as e:
        svc.refuse_protected_target("worker")
    assert e.value.code == "restart_target_unknown"
