"""trinity#4984 (a) and #4986 (c): two readers of a permission edge that said
nothing when the edge had no effect.

An edge S -> T has an effect only while S's owner can open T (trinity#4577,
`db.owner_can_use_edge`). The Permissions tab says so; two other readers did
not:

(a) `GET /api/agents/permissions-edges` (the bulk edge read; the dashboard
    graph that drew it was removed in #1689) returned an edge with no effect
    exactly like a working one. It now marks every edge whose SOURCE the caller
    may manage with `owner_has_access` — the tab's field, meaning and audience.
(c) An event subscription whose deliveries permissions refuse (the subscriber's
    owner cannot open the source, or the edge is gone) looked exactly like a
    delivering one. Each row the caller may manage now carries
    `permission_block_reason`, computed by the same function delivery asks.

Neither field is ever shown to a caller who cannot manage the edge's source /
the subscription's subscriber: the key is ABSENT, not null, and the tests pin
the response's key set.

Fixture (real schema via ``db_harness``, SQLite always, PostgreSQL when
``TEST_POSTGRES_URL`` is set): admin; alice (user) owns S, U and CHILD; bob
owns T, not shared with alice; carol has S and T shared with her. Docker reads
are stubbed explicitly.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
while str(_BACKEND) in sys.path:
    sys.path.remove(str(_BACKEND))
sys.path.insert(0, str(_BACKEND))
_TESTS = str(Path(__file__).resolve().parents[1])
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)

from db_harness import db_backend, seed_agent, seed_user  # noqa: E402,F401
from query_counter import count_queries  # noqa: E402

import dependencies  # noqa: E402
from models import User  # noqa: E402

pytestmark = pytest.mark.unit

ADMIN, ALICE, BOB, CAROL = "admin", "alice", "bob", "carol"
S, T, U = "s-source", "t-target", "u-own"
CHILD = "s-child"
ALICE_EMAIL, BOB_EMAIL, CAROL_EMAIL = (
    "alice@example.com",
    "bob@example.com",
    "carol@example.com",
)

EDGE_KEYS = {"source", "target"}
MARKED_EDGE_KEYS = {"source", "target", "owner_has_access"}
SUB_KEYS = {
    "id", "subscriber_agent", "source_agent", "event_type", "target_message",
    "enabled", "created_at", "updated_at", "created_by",
}
MANAGED_SUB_KEYS = SUB_KEYS | {"permission_block_reason"}


def _admin() -> User:
    return User(id=1, username=ADMIN, role="admin")


def _alice() -> User:
    return User(id=2, username=ALICE, email=ALICE_EMAIL, role="user")


def _carol() -> User:
    return User(id=4, username=CAROL, email=CAROL_EMAIL, role="user")


def _key(agent: str) -> User:
    """An alice-owned agent's injected key: resolves to alice, carrying her role."""
    return User(id=2, username=ALICE, email=ALICE_EMAIL, role="user",
                mcp_scope="agent", agent_name=agent)


def _set_email(username: str, email: str) -> None:
    from sqlalchemy import text
    from db.engine import get_engine

    with get_engine().begin() as conn:
        conn.execute(text("UPDATE users SET email = :e WHERE username = :u"),
                     {"e": email, "u": username})


def _set_role(username: str, role: str) -> None:
    from sqlalchemy import text
    from db.engine import get_engine

    with get_engine().begin() as conn:
        conn.execute(text("UPDATE users SET role = :r WHERE username = :u"),
                     {"r": role, "u": username})


def _set_owner(agent: str, owner_id: int) -> None:
    from sqlalchemy import text
    from db.engine import get_engine

    with get_engine().begin() as conn:
        conn.execute(text("UPDATE agent_ownership SET owner_id = :o WHERE agent_name = :a"),
                     {"o": owner_id, "a": agent})


class _Key:
    id = "key-s"


_RUNNING: dict = {}


@pytest.fixture
def fleet(db_backend, monkeypatch):  # noqa: F811 — the harness fixture, by name
    from database import db
    from services.agent_service import helpers, permissions as perms

    seed_user(1, ADMIN, role="admin")
    seed_user(2, ALICE, role="user")
    seed_user(3, BOB, role="user")
    seed_user(4, CAROL, role="user")
    for user, email in ((ALICE, ALICE_EMAIL), (BOB, BOB_EMAIL), (CAROL, CAROL_EMAIL)):
        _set_email(user, email)
    seed_agent(S, owner_id=2)
    seed_agent(U, owner_id=2)
    seed_agent(CHILD, owner_id=2)
    seed_agent(T, owner_id=3)
    db.share_agent(S, ALICE, CAROL_EMAIL)
    db.share_agent(T, BOB, CAROL_EMAIL)

    # S spawned CHILD with the key it holds now.
    monkeypatch.setattr(dependencies.db, "get_agent_ephemeral_info",
                        lambda a: ({"spawned_by_agent": S, "spawned_by_key_id": _Key.id}
                                   if a == CHILD else None))
    monkeypatch.setattr(dependencies.db, "get_agent_mcp_api_key",
                        lambda a: _Key() if a == S else None)
    _RUNNING.clear()
    _RUNNING.update({n: "running" for n in (S, T, U, CHILD)})
    monkeypatch.setattr(perms, "get_agent_container",
                        lambda n: MagicMock() if n in _RUNNING else None)
    monkeypatch.setattr(perms, "agent_container_states", lambda: dict(_RUNNING))
    monkeypatch.setattr(helpers, "list_all_agents_fast",
                        lambda: [{"name": n, "status": s} for n, s in _RUNNING.items()])
    return db


def _seed(name: str, owner_id: int) -> None:
    seed_agent(name, owner_id=owner_id)
    _RUNNING[name] = "running"


def _client(user_factory, module: str):
    """The real router behind FastAPI; only the principal is replaced."""
    import importlib
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    router = importlib.import_module(module).router
    app.include_router(router)
    found = set()

    def walk(dependant):
        for sub in dependant.dependencies:
            if getattr(sub.call, "__name__", "") == "get_current_user":
                found.add(sub.call)
            walk(sub)

    for route in router.routes:
        if getattr(route, "dependant", None) is not None:
            walk(route.dependant)
    for call in found:
        app.dependency_overrides[call] = lambda: user_factory()
    return TestClient(app, raise_server_exceptions=True)


# ===========================================================================
# (a) the bulk edge read
# ===========================================================================


def _edges(user_factory):
    r = _client(user_factory, "routers.agents").get("/api/agents/permissions-edges")
    assert r.status_code == 200, r.text
    return {(e["source"], e["target"]): e for e in r.json()["edges"]}


def test_a1_an_admin_sees_which_edges_have_no_effect(fleet):
    fleet.add_agent_permission(S, T, created_by=ADMIN)  # alice cannot open T
    fleet.add_agent_permission(S, U, created_by=ALICE)
    fleet.add_agent_permission(S, S, created_by=ADMIN)  # a stored self edge: always usable
    rows = _edges(_admin)
    assert rows[(S, T)] == {"source": S, "target": T, "owner_has_access": False}
    assert rows[(S, U)] == {"source": S, "target": U, "owner_has_access": True}
    assert rows[(S, S)] == {"source": S, "target": S, "owner_has_access": True}


def test_a2_the_owner_sees_the_mark_on_her_agents_edges(fleet):
    fleet.add_agent_permission(S, U, created_by=ALICE)
    rows = _edges(_alice)
    assert set(rows[(S, U)]) == MARKED_EDGE_KEYS
    assert rows[(S, U)]["owner_has_access"] is True


def test_a3_a_shared_viewer_is_not_told_the_owners_access(fleet):
    """carol sees S and T (shared), manages neither: today's two keys exactly."""
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    rows = _edges(_carol)
    assert set(rows) == {(S, T)}
    assert set(rows[(S, T)]) == EDGE_KEYS


def test_a4_an_agents_own_key_marks_only_its_own_edges(fleet):
    """S's key manages S (and CHILD), not U: U's edge keeps today's shape, and
    no name outside the key's reach appears."""
    fleet.add_agent_permission(S, U, created_by=ALICE)
    fleet.add_agent_permission(U, S, created_by=ALICE)
    fleet.add_agent_permission(S, T, created_by=ADMIN)  # outside the key's reach
    r = _client(lambda: _key(S), "routers.agents").get("/api/agents/permissions-edges")
    assert r.status_code == 200, r.text
    assert T not in r.text
    rows = {(e["source"], e["target"]): e for e in r.json()["edges"]}
    assert rows[(S, U)] == {"source": S, "target": U, "owner_has_access": True}
    assert set(rows[(U, S)]) == EDGE_KEYS


@pytest.mark.parametrize("who", [_admin, _alice], ids=["admin", "non-admin-owner"])
def test_a5_the_mark_does_not_scale_with_sources_or_edges(fleet, who):
    from routers import agents as agents_router

    for x in ("x-1", "x-2"):
        _seed(x, 2)
    for i in range(6):
        _seed(f"y-{i}", 3)
        fleet.share_agent(f"y-{i}", BOB, ALICE_EMAIL)
    fleet.add_agent_permission(S, "y-0", created_by=ADMIN)
    with count_queries() as small:
        out_small = asyncio.run(agents_router.get_all_permission_edges(who()))
    for src, i in ((S, 1), ("x-1", 2), ("x-1", 3), ("x-2", 4), ("x-2", 5)):
        fleet.add_agent_permission(src, f"y-{i}", created_by=ADMIN)
    with count_queries() as large:
        out_large = asyncio.run(agents_router.get_all_permission_edges(who()))
    assert len(out_small["edges"]) == 1 and len(out_large["edges"]) == 6
    assert all(e["owner_has_access"] is True for e in out_large["edges"])
    assert large.count == small.count, large.report()


def test_a6_the_mark_follows_the_owners_access_with_no_write_to_the_edge(fleet):
    """Losing access another way (a demotion, an ownership change) keeps the
    edge, marked false, and restoring access marks it true again."""
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    assert _edges(_admin)[(S, T)]["owner_has_access"] is False
    _set_role(ALICE, "admin")
    assert _edges(_admin)[(S, T)]["owner_has_access"] is True
    _set_role(ALICE, "user")  # demoted
    assert _edges(_admin)[(S, T)]["owner_has_access"] is False
    _set_owner(S, 3)  # bob owns T
    assert _edges(_admin)[(S, T)]["owner_has_access"] is True
    _set_owner(S, 2)  # back to alice
    assert _edges(_admin)[(S, T)]["owner_has_access"] is False
    assert fleet.get_permitted_agents(S) == [T]  # the row stays throughout


def test_a6_an_unshare_takes_the_edge_so_nothing_is_left_to_mark(fleet):
    """Ending the share an edge rested on removes the edge (core-agent.md §9.3
    FR-3), so the bulk read shows no edge with no effect, and sharing again
    does not bring it back."""
    fleet.share_agent(T, BOB, ALICE_EMAIL)
    fleet.add_agent_permission(S, T, created_by=ALICE)
    assert _edges(_admin)[(S, T)]["owner_has_access"] is True
    fleet.unshare_agent(T, BOB, ALICE_EMAIL)
    assert (S, T) not in _edges(_admin)
    assert (S, T) not in _edges(_alice)
    fleet.share_agent(T, BOB, ALICE_EMAIL)
    assert (S, T) not in _edges(_admin)


def test_a7_an_unreadable_share_marks_the_edge_unusable_and_the_read_still_answers(
        fleet, monkeypatch):
    fleet.add_agent_permission(S, T, created_by=ADMIN)

    def boom(*a, **k):
        raise RuntimeError("db down")

    # A query BENEATH the owner-bound helper, not the helper itself.
    monkeypatch.setattr(fleet._agent_ops, "agents_shared_with_user", boom)
    rows = _edges(_admin)
    assert rows[(S, T)]["owner_has_access"] is False


def test_a7_a_failed_bound_read_marks_every_edge_of_that_owner_unusable(fleet, monkeypatch):
    """Two sources of one owner point at each other. When the owner-bound read
    fails (here: its user read), no edge of that owner may read usable —
    including the edge INTO whichever source the read was asked about."""
    fleet.add_agent_permission(S, U, created_by=ALICE)
    fleet.add_agent_permission(U, S, created_by=ALICE)

    class _NoUsers:
        def __getattr__(self, name):
            def boom(*a, **k):
                raise RuntimeError("db down")
            return boom

    # Only the bound's own reads fail; the audience and owner reads succeed.
    monkeypatch.setattr(fleet._permission_ops, "_user_ops", _NoUsers())
    rows = _edges(_admin)
    assert rows[(S, U)]["owner_has_access"] is False
    assert rows[(U, S)]["owner_has_access"] is False


def test_a7_an_unreadable_owner_read_fails_closed_on_both_sides(fleet, monkeypatch):
    """The owners read decides two things. For an admin (who manages every
    agent without it) a failed read marks the edge unusable, like the helper;
    for a non-admin it is also the audience, so nobody is told anything new."""
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    fleet.add_agent_permission(S, U, created_by=ALICE)
    from services.agent_service import permissions as perms

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(perms.db, "get_agent_owners", boom)
    admin_rows = _edges(_admin)
    assert admin_rows[(S, T)]["owner_has_access"] is False
    assert admin_rows[(S, U)]["owner_has_access"] is False
    assert set(_edges(_alice)[(S, U)]) == EDGE_KEYS


@pytest.mark.parametrize("who", [_admin, _alice, _carol, lambda: _key(S), lambda: _key(U)],
                         ids=["admin", "owner", "shared-viewer", "own-key", "sibling-key"])
def test_a_the_mark_follows_the_permissions_write_gate(fleet, who):
    """For every principal kind, an edge is marked exactly when the caller
    passes `_may_manage` (the Permissions tab's gate) for its source — one
    batch read standing in for a gate that reads each source's owner."""
    from services.agent_service import permissions as perms

    for source, target in ((S, U), (U, S), (CHILD, S), (T, S), (S, T)):
        fleet.add_agent_permission(source, target, created_by=ADMIN)
    rows = _edges(who)
    assert rows, "the caller should see at least one edge"
    marked = {src for (src, _), e in rows.items() if "owner_has_access" in e}
    assert marked == {src for (src, _) in rows if perms._may_manage(who(), src)}


# ===========================================================================
# (c) a subscription row says when permissions refuse its deliveries
# ===========================================================================


def _sub(fleet, subscriber, source, event_type="report.ready"):
    from db_models import EventSubscriptionCreate

    return fleet.create_event_subscription(
        subscriber,
        EventSubscriptionCreate(source_agent=source, event_type=event_type, target_message="go"),
        ADMIN,
    )


def _listed(user_factory, name=S, direction="subscriber"):
    """The list route over HTTP: `{id: row as the client receives it}`."""
    r = _client(user_factory, "routers.event_subscriptions").get(
        f"/api/agents/{name}/event-subscriptions", params={"direction": direction})
    assert r.status_code == 200, r.text
    return {row["id"]: row for row in r.json()["subscriptions"]}


ABSENT = "<key absent>"


def _reason(row):
    return row.get("permission_block_reason", ABSENT)


def test_c1_the_owner_sees_why_a_row_is_not_delivered(fleet):
    fleet.add_agent_permission(S, U, created_by=ALICE)
    fleet.add_agent_permission(S, T, created_by=ADMIN)  # alice cannot open T
    live, dead = _sub(fleet, S, U), _sub(fleet, S, T)
    rows = _listed(_alice)
    assert _reason(rows[dead.id]) == "owner_has_no_access"
    assert _reason(rows[live.id]) is None  # present, and null


def test_c2_a_removed_edge_reads_no_permission(fleet):
    fleet.add_agent_permission(S, U, created_by=ALICE)
    sub = _sub(fleet, S, U)
    fleet.remove_agent_permission(S, U)
    assert _reason(_listed(_alice)[sub.id]) == "no_permission"


def test_c5_each_direction_judges_a_row_by_its_own_subscriber(fleet):
    """direction=source lists other agents' subscriptions to S: a row is
    marked only when the caller may manage ITS subscriber."""
    fleet.add_agent_permission(U, S, created_by=ALICE)
    fleet.add_agent_permission(T, S, created_by=ADMIN)  # bob cannot open S
    fleet.add_agent_permission(S, U, created_by=ALICE)
    mine, bobs, own = _sub(fleet, U, S), _sub(fleet, T, S), _sub(fleet, S, U)

    src = _listed(_alice, direction="source")
    assert set(src) == {mine.id, bobs.id}
    assert _reason(src[mine.id]) is None
    assert set(src[bobs.id]) == SUB_KEYS  # alice does not manage T

    admin_src = _listed(_admin, direction="source")
    assert _reason(admin_src[bobs.id]) == "owner_has_no_access"

    both = _listed(_alice, direction="both")
    assert set(both) == {mine.id, bobs.id, own.id}
    assert _reason(both[own.id]) is None
    assert set(both[bobs.id]) == SUB_KEYS

    sub_only = _listed(_alice, direction="subscriber")
    assert set(sub_only) == {own.id}


class _Loopback:
    posts: list = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, headers=None):
        _Loopback.posts.append(url)
        return SimpleNamespace(status_code=200, text="")


def _delivers(sub) -> bool:
    import services.event_dispatch_service as eds

    event = SimpleNamespace(id="e1", source_agent=sub.source_agent,
                            event_type=sub.event_type, payload=None)
    _Loopback.posts = []
    with patch("httpx.AsyncClient", _Loopback):
        asyncio.run(eds.trigger_subscription(sub, event, agent_originated=True))
    return len(_Loopback.posts) == 1


def _agreement_world(fleet):
    fleet.add_agent_permission(S, U, created_by=ALICE)
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    fleet.add_agent_permission(S, CHILD, created_by=ALICE)
    subs = [_sub(fleet, S, U), _sub(fleet, S, T), _sub(fleet, S, S, "self.ping"),
            _sub(fleet, S, CHILD)]
    fleet.remove_agent_permission(S, CHILD)  # no_permission
    fleet.add_agent_permission(U, T, created_by=ADMIN)
    subs.append(_sub(fleet, U, T))
    return subs


def _boom(*a, **k):
    raise RuntimeError("db down")


_FAULTS = {
    "none": [],
    "owner-reads": [("_agent_ops", "get_agent_owner"), ("_agent_ops", "get_agent_owners")],
    "share-reads": [("_agent_ops", "can_user_access_agent"),
                    ("_agent_ops", "agents_shared_with_user")],
    "user-read": [("_user_ops", "get_user_by_username")],
}


@pytest.mark.parametrize("fault", list(_FAULTS))
def test_c6_c10_the_row_says_exactly_what_delivery_does(fleet, monkeypatch, fault):
    """Permission side only (the hourly budget is stubbed open). For every row,
    the single and the batch form agree, and `None` iff delivery posts —
    including when a query beneath the owner-bound helper raises."""
    import services.event_dispatch_service as eds

    monkeypatch.setattr(eds, "_within_fire_budget", AsyncMock(return_value=True))
    subs = _agreement_world(fleet)
    perm_ops = fleet._permission_ops
    for owner, attr in _FAULTS[fault]:
        monkeypatch.setattr(getattr(perm_ops, owner), attr, _boom)
    if fault == "none":
        # The rows the client receives (admin: manages every subscriber).
        listed = {**_listed(_admin, S), **_listed(_admin, U)}
        for sub in subs:
            assert (_reason(listed[sub.id]) is None) == _delivers(sub), (
                sub.source_agent, _reason(listed[sub.id]))
    batch = eds.permission_block_reasons(subs)
    for sub in subs:
        single = eds.permission_block_reason(sub)
        assert batch[sub.id] == single, (fault, sub.subscriber_agent, sub.source_agent)
        assert (single is None) == _delivers(sub), (fault, sub.source_agent, single)
    if fault == "none":
        assert [batch[s.id] for s in subs] == [
            None, "owner_has_no_access", None, "no_permission", "owner_has_no_access"]
    else:
        # Fail closed: the self-subscription still delivers; every edge row is refused.
        assert [batch[s.id] for s in subs][2] is None
        assert all(batch[s.id] == "owner_has_no_access" for s in subs if s.source_agent in (U, T))


def test_c10_an_unreadable_edge_reads_unreadable_in_both_forms(fleet, monkeypatch):
    import services.event_dispatch_service as eds

    monkeypatch.setattr(eds, "_within_fire_budget", AsyncMock(return_value=True))
    fleet.add_agent_permission(S, U, created_by=ALICE)
    sub, self_sub = _sub(fleet, S, U), _sub(fleet, S, S, "self.ping")
    monkeypatch.setattr(fleet._permission_ops, "is_permitted", _boom)
    monkeypatch.setattr(fleet._permission_ops, "get_permitted_agents", _boom)
    rows = _listed(_alice)
    assert _reason(rows[sub.id]) == "unreadable"
    assert _reason(rows[self_sub.id]) is None
    assert _delivers(sub) is False
    assert eds.permission_block_reason(sub) == "unreadable"
    assert eds.permission_block_reasons([sub, self_sub]) == {sub.id: "unreadable",
                                                            self_sub.id: None}


def test_c8_marking_a_list_does_not_scale_with_its_rows(fleet):
    for i in range(5):
        _seed(f"src-{i}", 3 if i % 2 else 2)
        fleet.add_agent_permission(S, f"src-{i}", created_by=ADMIN)
    _sub(fleet, S, "src-1")  # bob's: the share read runs in both counts
    with count_queries() as small:
        rows_small = _listed(_alice)
    for i in (0, 2, 3, 4):
        _sub(fleet, S, f"src-{i}")
    with count_queries() as large:
        rows_large = _listed(_alice)
    assert len(rows_small) == 1 and len(rows_large) == 5
    assert sorted(_reason(r) or "-" for r in rows_large.values()) == [
        "-", "-", "-", "owner_has_no_access", "owner_has_no_access"]
    assert large.count == small.count, large.report()


def test_c9_an_unshare_takes_the_permission_and_a_reshare_does_not_resume(fleet, monkeypatch):
    """A subscription made while the owner could open the source, then the
    share was ended: the subscriber -> source permission went with it
    (core-agent.md §9.3 FR-3), so the row reads `no_permission`. The
    subscription is kept, but sharing again does not resume delivery; granting
    the permission again does."""
    import services.event_dispatch_service as eds

    monkeypatch.setattr(eds, "_within_fire_budget", AsyncMock(return_value=True))
    fleet.share_agent(T, BOB, ALICE_EMAIL)
    fleet.add_agent_permission(S, T, created_by=ALICE)
    sub = _sub(fleet, S, T)
    assert _reason(_listed(_alice)[sub.id]) is None
    fleet.unshare_agent(T, BOB, ALICE_EMAIL)
    assert _reason(_listed(_alice)[sub.id]) == "no_permission"
    assert _delivers(sub) is False
    fleet.share_agent(T, BOB, ALICE_EMAIL)
    assert _reason(_listed(_alice)[sub.id]) == "no_permission"
    assert _delivers(sub) is False
    fleet.add_agent_permission(S, T, created_by=ALICE)
    assert _reason(_listed(_alice)[sub.id]) is None
    assert _delivers(sub) is True


def test_c9_a_demoted_owner_keeps_the_permission_and_restored_access_resumes(
        fleet, monkeypatch):
    """An owner who loses access another way keeps the permission: the row
    reads `owner_has_no_access` until the access returns."""
    import services.event_dispatch_service as eds

    monkeypatch.setattr(eds, "_within_fire_budget", AsyncMock(return_value=True))
    _set_role(ALICE, "admin")
    fleet.add_agent_permission(S, T, created_by=ALICE)
    sub = _sub(fleet, S, T)
    assert _reason(_listed(_alice)[sub.id]) is None
    _set_role(ALICE, "user")
    assert _reason(_listed(_alice)[sub.id]) == "owner_has_no_access"
    assert _delivers(sub) is False
    assert fleet.get_permitted_agents(S) == [T]
    _set_role(ALICE, "admin")
    assert _reason(_listed(_alice)[sub.id]) is None
    assert _delivers(sub) is True


def test_c11_an_ownership_transfer_moves_the_bound_to_the_new_owner(fleet, monkeypatch):
    import services.event_dispatch_service as eds

    monkeypatch.setattr(eds, "_within_fire_budget", AsyncMock(return_value=True))
    fleet.add_agent_permission(S, U, created_by=ALICE)
    sub = _sub(fleet, S, U)
    _set_owner(S, 3)  # bob now owns S; U stays alice's, not shared with bob
    assert _reason(_listed(_admin)[sub.id]) == "owner_has_no_access"
    assert _delivers(sub) is False


# ---------------------------------------------------------------------------
# The HTTP shape: the key is present (even when null) for a manager and
# absent for everyone else, on all four routes that return a subscription.
# ---------------------------------------------------------------------------


def _http_world(fleet):
    fleet.add_agent_permission(S, U, created_by=ALICE)
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    fleet.add_agent_permission(U, S, created_by=ALICE)  # lets U's key read S
    return {"dead": _sub(fleet, S, T), "self": _sub(fleet, S, S, "self.ping")}


def test_c3_c12_a_manager_gets_the_key_on_every_route(fleet):
    w = _http_world(fleet)
    c = _client(_alice, "routers.event_subscriptions")

    listed = c.get(f"/api/agents/{S}/event-subscriptions")
    assert listed.status_code == 200, listed.text
    rows = {r["id"]: r for r in listed.json()["subscriptions"]}
    for row in rows.values():
        assert set(row) == MANAGED_SUB_KEYS
    assert rows[w["dead"].id]["permission_block_reason"] == "owner_has_no_access"
    assert rows[w["self"].id]["permission_block_reason"] is None  # present, and null

    got = c.get(f"/api/event-subscriptions/{w['dead'].id}")
    assert got.status_code == 200, got.text
    assert set(got.json()) == MANAGED_SUB_KEYS
    assert got.json()["permission_block_reason"] == "owner_has_no_access"

    put = c.put(f"/api/event-subscriptions/{w['dead'].id}", json={"target_message": "again"})
    assert put.status_code == 200, put.text
    assert set(put.json()) == MANAGED_SUB_KEYS
    assert put.json()["permission_block_reason"] == "owner_has_no_access"

    post = c.post(f"/api/agents/{S}/event-subscriptions",
                  json={"source_agent": U, "event_type": "report.ready", "target_message": "go"})
    assert post.status_code == 201, post.text
    assert set(post.json()) == MANAGED_SUB_KEYS
    assert post.json()["permission_block_reason"] is None


def test_c12_an_unreadable_audience_leaves_the_key_off_put_and_post(fleet, monkeypatch):
    """The owner passes PUT's and POST's gates, but if who-may-manage cannot be
    read the field is left unset — and the route must then send no key, not a
    null that reads as "permissions do not block delivery"."""
    w = _http_world(fleet)
    from services.agent_service import permissions as perms

    def boom(*a, **k):
        raise RuntimeError("db down")

    # The facade read the audience uses; the routes' own gates read beneath it.
    monkeypatch.setattr(perms.db, "get_user_by_username", boom)
    c = _client(_alice, "routers.event_subscriptions")
    put = c.put(f"/api/event-subscriptions/{w['dead'].id}", json={"target_message": "again"})
    assert put.status_code == 200, put.text
    assert set(put.json()) == SUB_KEYS
    post = c.post(f"/api/agents/{S}/event-subscriptions",
                  json={"source_agent": U, "event_type": "report.ready", "target_message": "go"})
    assert post.status_code == 201, post.text
    assert set(post.json()) == SUB_KEYS


@pytest.mark.parametrize("who", [_carol, lambda: _key(U)], ids=["shared-viewer", "sibling-key"])
def test_c4_c12_a_caller_who_cannot_manage_the_subscriber_gets_todays_keys(fleet, who):
    w = _http_world(fleet)
    c = _client(who, "routers.event_subscriptions")

    listed = c.get(f"/api/agents/{S}/event-subscriptions", params={"direction": "both"})
    assert listed.status_code == 200, listed.text
    assert listed.json()["subscriptions"]
    for row in listed.json()["subscriptions"]:
        if row["subscriber_agent"] == S:
            assert set(row) == SUB_KEYS, row

    got = c.get(f"/api/event-subscriptions/{w['dead'].id}")
    assert got.status_code == 200, got.text
    assert set(got.json()) == SUB_KEYS

    # PUT and POST are owner-tier: neither caller passes their gate.
    put = c.put(f"/api/event-subscriptions/{w['dead'].id}", json={"target_message": "x"})
    assert put.status_code in (403, 404), put.text
    assert "permission_block_reason" not in put.text
    post = c.post(f"/api/agents/{S}/event-subscriptions",
                  json={"source_agent": U, "event_type": "other.ready", "target_message": "go"})
    assert post.status_code in (403, 404), post.text
    assert "permission_block_reason" not in post.text
