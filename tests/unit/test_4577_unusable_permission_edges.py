"""trinity#4577 — a permission edge the calling agent's owner cannot use.

An `agent_permissions` edge S -> T meant two things. The backend's use gate and
an agent key's fleet view bound it by the owner of S (ent#629, ent#872): S may
call T only while S's owner can open T. The write path checked the CALLER
instead (an admin could grant S -> T for a non-admin owner, or to an agent that
does not exist), the permissions read reported the stored edge with no sign it
was unusable, and the other readers — the MCP fence's `/reach`, shared folders,
event subscriptions, cross-agent metric eligibility, the peer-skill warning and
the prompt's collaborators line — honoured the edge alone, so revoking a share
stopped calls but not a read-write folder mount or event delivery.

The rule now has one home (`PermissionOperations.owner_can_use_edge` and its
batch form) and every reader applies it. The bound never deletes the edge row:
restore the owner's access and it works again. Ending a share does delete the
edges that rested on it (core-agent.md §9.3 FR-3), so an unshare leaves no
row "with no effect" behind (r6).

Fixture (real schema via ``db_harness``, SQLite always, PostgreSQL when
``TEST_POSTGRES_URL`` is set): admin; alice (user) owns S and U; bob owns T, not
shared with alice; carol has S and T shared with her. Docker reads are stubbed
explicitly so no case fails for an unrelated reason.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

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
ADMIN_AGENT = "a-admins"
MISSING = "no-such-agent"
ALICE_EMAIL, BOB_EMAIL, CAROL_EMAIL = (
    "alice@example.com",
    "bob@example.com",
    "carol@example.com",
)

OWNER_CAUSE = (
    "Agent '{t}' can't be permitted: the owner of '{s}' has no access to it, "
    "so the permission would have no effect. Share '{t}' with them first."
)
SUB_REFUSED = (
    "Agent '{n}' can't subscribe to '{s}': it needs permission to call it, "
    "and its owner needs access to it. Check the Permissions tab."
)


def _admin() -> User:
    return User(id=1, username=ADMIN, role="admin")


def _alice() -> User:
    return User(id=2, username=ALICE, email=ALICE_EMAIL, role="user")


def _carol() -> User:
    return User(id=4, username=CAROL, email=CAROL_EMAIL, role="user")


def _s_key() -> User:
    """S's injected key: resolves to its owner alice, carrying her role."""
    return User(
        id=2,
        username=ALICE,
        email=ALICE_EMAIL,
        role="user",
        mcp_scope="agent",
        agent_name=S,
    )


def _set_email(username: str, email: str) -> None:
    from sqlalchemy import text
    from db.engine import get_engine

    with get_engine().begin() as conn:
        conn.execute(
            text("UPDATE users SET email = :e WHERE username = :u"),
            {"e": email, "u": username},
        )


def _set_owner(agent: str, owner_id: int) -> None:
    from sqlalchemy import text
    from db.engine import get_engine

    with get_engine().begin() as conn:
        conn.execute(
            text("UPDATE agent_ownership SET owner_id = :o WHERE agent_name = :a"),
            {"o": owner_id, "a": agent},
        )


class _Key:
    id = "key-s"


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
    seed_agent(ADMIN_AGENT, owner_id=1)
    db.share_agent(S, ALICE, CAROL_EMAIL)
    db.share_agent(T, BOB, CAROL_EMAIL)

    # S spawned CHILD with the key it holds now (the spawn branch of `/reach`).
    monkeypatch.setattr(
        dependencies.db,
        "get_agent_ephemeral_info",
        lambda a: (
            {"spawned_by_agent": S, "spawned_by_key_id": _Key.id}
            if a == CHILD
            else None
        ),
    )
    monkeypatch.setattr(
        dependencies.db, "get_agent_mcp_api_key", lambda a: _Key() if a == S else None
    )
    # Docker: every seeded agent has a running container.
    running = {n: "running" for n in (S, T, U, CHILD, ADMIN_AGENT)}
    monkeypatch.setattr(
        perms, "get_agent_container", lambda n: MagicMock() if n in running else None
    )
    monkeypatch.setattr(perms, "agent_container_states", lambda: dict(running))
    monkeypatch.setattr(
        helpers,
        "list_all_agents_fast",
        lambda: [{"name": n, "status": s} for n, s in running.items()],
    )
    return db


def _status(fn, *args, **kwargs):
    try:
        out = fn(*args, **kwargs)
        if asyncio.iscoroutine(out):
            asyncio.run(out)
        return 200, None
    except HTTPException as e:
        return e.status_code, e.detail


def _reach(source, target, user):
    from services.agent_service.permissions import agent_reach_logic

    return agent_reach_logic(source, target, user)["reachable"]


def _rows(source, user, *, strict):
    from services.agent_service.permissions import get_agent_permissions_logic

    out = asyncio.run(get_agent_permissions_logic(source, user, strict=strict))
    return {r["name"]: r for r in out["available_agents"]}


def _put(source, targets, user):
    from services.agent_service.permissions import set_agent_permissions_logic

    return set_agent_permissions_logic(
        source, {"permitted_agents": targets}, user, MagicMock()
    )


def _post(source, target, user):
    from services.agent_service.permissions import add_agent_permission_logic

    return add_agent_permission_logic(source, target, user, MagicMock())


# ---------------------------------------------------------------------------
# The MCP fence's answer (`GET /api/agents/{S}/reach/{T}`)
# ---------------------------------------------------------------------------


def test_r1_reach_is_false_when_the_owner_cannot_open_the_target(fleet):
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    assert _reach(S, T, _s_key()) is False


def test_r1_reach_now_agrees_with_the_backend_gate(fleet):
    """The fence and the gate give one answer: no `/reach` yes followed by a 404."""
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    assert _status(dependencies.get_authorized_agent, T, _s_key())[0] == 404
    assert _reach(S, T, _s_key()) is False


@pytest.mark.parametrize(
    "source,target,key",
    [
        (S, S, "s"),  # itself, non-admin owner
        (S, U, "s"),  # an edge to an agent the owner owns
        (S, CHILD, "s"),  # spawned with the key it holds now, no edge
        (
            ADMIN_AGENT,
            T,
            "admin",
        ),  # an admin-owned source with an edge to a foreign agent
    ],
)
def test_g1_reach_still_true_where_the_owner_can_use_it(fleet, source, target, key):
    fleet.add_agent_permission(S, U, created_by=ALICE)
    fleet.add_agent_permission(ADMIN_AGENT, T, created_by=ADMIN)
    user = (
        _s_key()
        if key == "s"
        else User(
            id=1,
            username=ADMIN,
            role="admin",
            mcp_scope="agent",
            agent_name=ADMIN_AGENT,
        )
    )
    assert _reach(source, target, user) is True


def test_r7_a_shared_viewer_cannot_ask_reach(fleet):
    """carol can open S and T. The boolean would tell her whether S's owner can
    open T — the same disclosure as the row field she is not given."""
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    assert _status(_reach, S, T, _carol()) == (
        403,
        "You don't have permission to access this agent",
    )


def test_r7_a_sibling_agents_key_with_an_edge_cannot_ask_reach(fleet):
    """U is alice's too and holds an edge U -> S, so its key may CALL S (use
    tier), but an edge is never "may manage": it is not S's own key and not a
    manager of S, so it may not ask what S reaches (trinity-enterprise#629)."""
    fleet.add_agent_permission(U, S, created_by=ALICE)
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    u_key = User(id=2, username=ALICE, email=ALICE_EMAIL, role="user",
                 mcp_scope="agent", agent_name=U)
    assert dependencies.agent_may_reach(u_key, S) is True       # it may call S
    assert _status(_reach, S, T, u_key) == (403, "You don't have permission to access this agent")


def test_r7_a_manager_may_ask_reach(fleet):
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    assert _reach(S, T, _admin()) is False
    assert _reach(S, T, _alice()) is False


def test_r11_reach_follows_the_keys_user_and_the_row_follows_the_recorded_owner(fleet):
    """Ownership of S moved to bob; S's key still resolves to alice (a key is
    not re-minted on transfer) and S stays shared with her. `/reach` predicts
    the gate for THAT key, both directions; the row field names the recorded owner."""
    _set_owner(S, 3)
    fleet.share_agent(S, BOB, ALICE_EMAIL)
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    fleet.add_agent_permission(S, U, created_by=ADMIN)
    key = _s_key()
    # T: bob (recorded owner) can open it, alice (the key's user) cannot.
    assert _status(dependencies.get_authorized_agent, T, key)[0] == 404
    assert _reach(S, T, key) is False
    # U: alice can open it, bob cannot.
    assert _status(dependencies.get_authorized_agent, U, key)[0] == 200
    assert _reach(S, U, key) is True
    rows = _rows(S, _admin(), strict=False)
    assert rows[T]["owner_has_access"] is True
    assert rows[U]["owner_has_access"] is False


# ---------------------------------------------------------------------------
# Writing an edge
# ---------------------------------------------------------------------------


def test_r2_admin_put_of_an_unusable_target_is_refused_with_the_cause(fleet):
    assert _status(_put, S, [U, T], _admin()) == (400, OWNER_CAUSE.format(t=T, s=S))
    assert fleet.get_permitted_agents(S) == []


def test_r3_admin_post_of_an_unusable_target_is_refused_with_the_cause(fleet):
    assert _status(_post, S, T, _admin()) == (400, OWNER_CAUSE.format(t=T, s=S))
    assert fleet.get_permitted_agents(S) == []


def test_r3_post_refuses_even_when_the_edge_is_already_stored(fleet):
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    assert _status(_post, S, T, _admin()) == (400, OWNER_CAUSE.format(t=T, s=S))


@pytest.mark.parametrize("source", [S, ADMIN_AGENT])
def test_r10_admin_write_to_a_missing_agent_is_refused_uniformly(fleet, source):
    assert _status(_put, source, [MISSING], _admin()) == (
        400,
        f"Agent '{MISSING}' does not exist or is not accessible",
    )
    assert _status(_post, source, MISSING, _admin()) == (
        400,
        f"Target agent '{MISSING}' does not exist or is not accessible",
    )
    assert fleet.get_permitted_agents(source) == []


def test_g2_a_save_keeps_an_existing_unusable_edge(fleet):
    """PUT is a full replacement: an unrelated Save must not fail on old data."""
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    assert _status(_put, S, [T, U], _admin()) == (200, None)
    assert fleet.get_permitted_agents(S) == [T, U]


def test_g3_the_owner_cannot_tell_a_hidden_agent_from_a_missing_one(fleet):
    """alice cannot open T. Her refusal for T and for a name that does not exist
    is the same text once the echoed name is normalised (Invariant #8)."""

    def norm(detail, name):
        return detail.replace(f"'{name}'", "'<x>'")

    put_t, put_m = _status(_put, S, [T], _alice()), _status(
        _put, S, [MISSING], _alice()
    )
    assert put_t[0] == put_m[0] == 400
    assert norm(put_t[1], T) == norm(put_m[1], MISSING)
    post_t, post_m = _status(_post, S, T, _alice()), _status(
        _post, S, MISSING, _alice()
    )
    assert post_t[0] == post_m[0] == 400
    assert norm(post_t[1], T) == norm(post_m[1], MISSING)


def test_the_owner_may_still_grant_an_agent_she_can_open(fleet):
    fleet.share_agent(T, BOB, ALICE_EMAIL)
    assert _status(_post, S, T, _alice()) == (200, None)
    assert _status(_put, S, [T, U], _alice()) == (200, None)
    assert fleet.get_permitted_agents(S) == [T, U]


# ---------------------------------------------------------------------------
# Reading the edges
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("strict", [False, True], ids=["lenient", "strict"])
def test_r4_r5_a_manager_sees_which_edges_the_owner_cannot_use(fleet, strict):
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    fleet.add_agent_permission(S, U, created_by=ALICE)
    rows = _rows(S, _admin(), strict=strict)
    assert rows[T]["owner_has_access"] is False
    assert rows[T]["permitted"] is True  # still "stored"
    assert rows[U]["owner_has_access"] is True
    assert rows[CHILD]["owner_has_access"] is True and rows[CHILD]["permitted"] is False


@pytest.mark.parametrize("strict", [False, True], ids=["lenient", "strict"])
def test_g4_the_agents_own_key_sees_its_reach_all_usable(fleet, strict):
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    fleet.add_agent_permission(S, U, created_by=ALICE)
    rows = _rows(S, _s_key(), strict=strict)
    assert set(rows) == {U}  # edges ∩ what the owner can open (ent#872)
    assert all(r["owner_has_access"] is True for r in rows.values())


@pytest.mark.parametrize("strict", [False, True], ids=["lenient", "strict"])
def test_g5_a_shared_viewer_is_not_told_the_owners_access(fleet, strict):
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    rows = _rows(S, _carol(), strict=strict)
    assert T in rows
    assert all("owner_has_access" not in r for r in rows.values())


def test_r6_an_unshare_removes_the_edge_and_a_reshare_does_not_bring_it_back(fleet):
    # Ending a share withdraws the edges that rested on it (core-agent.md §9.3
    # FR-3), so an unshare leaves no row "with no effect" behind.
    fleet.share_agent(T, BOB, ALICE_EMAIL)
    assert _status(_post, S, T, _alice()) == (200, None)
    assert _reach(S, T, _s_key()) is True
    assert _rows(S, _admin(), strict=False)[T]["owner_has_access"] is True

    fleet.unshare_agent(T, BOB, ALICE_EMAIL)
    assert _reach(S, T, _s_key()) is False
    assert fleet.get_permitted_agents(S) == []  # the row is gone
    # The tab shows an ungranted row it cannot grant, not "Granted, but has no effect".
    row = _rows(S, _admin(), strict=False)[T]
    assert (row["permitted"], row["owner_has_access"]) == (False, False)

    fleet.share_agent(T, BOB, ALICE_EMAIL)
    assert _reach(S, T, _s_key()) is False
    assert fleet.get_permitted_agents(S) == []


# ---------------------------------------------------------------------------
# The predicate (db layer)
# ---------------------------------------------------------------------------

_CASES = [
    (S, S),  # itself
    (S, U),  # owned by the same owner
    (S, T),  # foreign, not shared
    (ADMIN_AGENT, T),  # admin owner
    (S, MISSING),  # missing target
    ("orphan-src", U),  # source with no ownership row (no owner)
]


@pytest.mark.parametrize("source,target", _CASES)
def test_g6_batch_equals_single(fleet, source, target):
    single = fleet.owner_can_use_edge(source, target)
    assert (target in fleet.owner_usable_targets(source, [target])) is single
    many = fleet.owner_usable_targets(source, [S, T, U, CHILD, ADMIN_AGENT, MISSING])
    assert (target in many) is single or target not in (
        S,
        T,
        U,
        CHILD,
        ADMIN_AGENT,
        MISSING,
    )


def test_g6_the_answers(fleet):
    assert fleet.owner_can_use_edge(S, U) is True
    assert fleet.owner_can_use_edge(S, T) is False
    assert fleet.owner_can_use_edge(ADMIN_AGENT, T) is True
    assert fleet.owner_can_use_edge(ADMIN_AGENT, MISSING) is False
    assert fleet.owner_can_use_edge("orphan-src", U) is False
    fleet.share_agent(T, BOB, ALICE_EMAIL)
    assert fleet.owner_can_use_edge(S, T) is True
    assert fleet.owner_usable_targets(S, [T, U, MISSING]) == {T, U}
    # an explicit owner overrides the recorded one
    assert fleet.owner_can_use_edge(S, T, owner_username=CAROL) is True
    assert fleet.owner_can_use_edge(S, U, owner_username=BOB) is False


def test_g6_a_failing_owner_lookup_fails_closed(fleet, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(fleet._agent_ops, "get_agent_owner", boom)
    monkeypatch.setattr(fleet._agent_ops, "get_agent_owners", boom)
    assert fleet.owner_can_use_edge(S, U) is False
    assert fleet.owner_usable_targets(S, [U, T]) == set()


def test_g6_a_failing_owner_lookup_is_logged_with_its_cause(fleet, monkeypatch, caplog):
    # A read error answers "no", so the log is the only place that tells it
    # from a real "no": it must carry the exception, not only the agent names.
    def boom(*a, **k):
        raise RuntimeError("owner read failed: pool exhausted")

    monkeypatch.setattr(fleet._agent_ops, "get_agent_owner", boom)
    monkeypatch.setattr(fleet._agent_ops, "get_agent_owners", boom)
    for call in (lambda: fleet.owner_can_use_edge(S, U),
                 lambda: fleet.owner_usable_targets(S, [U, T])):
        caplog.clear()
        with caplog.at_level("WARNING", logger="db.permissions"):
            call()
        records = [r for r in caplog.records if r.name == "db.permissions"]
        assert len(records) == 1, caplog.text
        assert records[0].exc_info and records[0].exc_info[0] is RuntimeError
        assert "pool exhausted" in caplog.text


def test_g6_the_batch_does_not_scale_with_the_names(fleet):
    for i in range(6):
        seed_agent(f"x-{i}", owner_id=3)
    with count_queries() as small:
        fleet.owner_usable_targets(S, [T, U])
    with count_queries() as large:
        fleet.owner_usable_targets(S, [T, U] + [f"x-{i}" for i in range(6)])
    assert large.count == small.count, large.report()


# ---------------------------------------------------------------------------
# The other readers (an edge the owner cannot use has no effect anywhere)
# ---------------------------------------------------------------------------


def _folders(fleet):
    fleet.upsert_shared_folder_config(T, expose_enabled=True)
    fleet.upsert_shared_folder_config(U, expose_enabled=True)
    fleet.upsert_shared_folder_config(S, consume_enabled=True)
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    fleet.add_agent_permission(S, U, created_by=ALICE)


def test_r12_the_folder_accessor_offers_only_usable_edges(fleet):
    _folders(fleet)
    assert fleet.get_available_shared_folders(S) == [U]
    assert fleet.get_consuming_agents(T) == []
    assert fleet.get_consuming_agents(U) == [S]


def test_r12_the_create_path_is_bounded_by_the_owner_it_passes(fleet):
    # At creation the ownership row is written after the mounts are built
    # (core-agent.md §9.3 FR-1), so the create path passes the creator; an
    # agent with no recorded owner and no owner passed mounts nothing.
    new = "n-new"
    _folders(fleet)
    fleet.add_agent_permission(new, T, created_by=ADMIN)
    fleet.add_agent_permission(new, U, created_by=ALICE)
    assert fleet.get_available_shared_folders(new) == []
    assert fleet.get_available_shared_folders(new, owner_username=ALICE) == [U]
    assert fleet.get_available_shared_folders(new, owner_username=BOB) == [T]
    assert set(fleet.get_available_shared_folders(new, owner_username=ADMIN)) == {T, U}


def _container(*sources):
    return SimpleNamespace(
        attrs={
            "Mounts": [
                {"Destination": f"/home/developer/shared-in/{s}"} for s in sources
            ]
        },
        status="running",
    )


def test_r13_a_revoked_share_makes_the_live_mount_drift(fleet, monkeypatch):
    from services.agent_service import helpers

    monkeypatch.setattr(helpers, "volume_get", AsyncMock(return_value=object()))
    _folders(fleet)
    fleet.share_agent(T, BOB, ALICE_EMAIL)
    # A share mounts read-only, the owner's own agent read-write (§9.3 FR-1).
    live = _container(T, U)
    live.attrs["Mounts"][0]["RW"] = False
    assert asyncio.run(helpers.check_shared_folder_mounts_match(live, S)) is True
    fleet.unshare_agent(T, BOB, ALICE_EMAIL)
    assert fleet.get_permitted_agents(S) == [U]  # the edge to T went with the share
    assert asyncio.run(helpers.check_shared_folder_mounts_match(live, S)) is False


def test_r14_folder_status_says_restart_while_a_revoked_mount_is_live(
    fleet, monkeypatch
):
    from services.agent_service import folders

    _folders(fleet)
    monkeypatch.setattr(folders, "get_agent_container", lambda n: _container(T, U))
    monkeypatch.setattr(folders, "container_reload", AsyncMock())
    out = asyncio.run(folders.get_agent_folders_logic(S, _admin()))
    assert [f["source_agent"] for f in out["consumed_folders"]] == [U]
    assert out["restart_required"] is True


def test_r14_folder_status_is_quiet_when_the_mounts_match(fleet, monkeypatch):
    from services.agent_service import folders

    _folders(fleet)
    monkeypatch.setattr(folders, "get_agent_container", lambda n: _container(U))
    monkeypatch.setattr(folders, "container_reload", AsyncMock())
    out = asyncio.run(folders.get_agent_folders_logic(S, _admin()))
    assert out["restart_required"] is False


def _subscribe(name, source, user):
    from routers import event_subscriptions as es
    from db_models import EventSubscriptionCreate

    return es.create_event_subscription(
        name,
        EventSubscriptionCreate(
            source_agent=source, event_type="report.ready", target_message="go"
        ),
        user,
    )


@pytest.mark.parametrize(
    "source,edge",
    [(T, True), (T, False), (MISSING, True)],
    ids=["unusable-edge", "no-edge", "missing"],
)
def test_r15_a_subscription_needs_a_usable_edge_and_says_so_uniformly(
    fleet, source, edge
):
    if edge:
        fleet.add_agent_permission(S, source, created_by=ADMIN)
    assert _status(_subscribe, S, source, _alice()) == (
        403,
        SUB_REFUSED.format(n=S, s=source),
    )


def test_g7_usable_and_self_subscriptions_still_succeed(fleet):
    fleet.add_agent_permission(S, U, created_by=ALICE)
    assert asyncio.run(_subscribe(S, U, _alice())).source_agent == U
    assert asyncio.run(_subscribe(S, S, _alice())).source_agent == S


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


def _deliver(fleet, monkeypatch, source):
    import services.event_dispatch_service as eds
    from db_models import EventSubscriptionCreate

    monkeypatch.setattr(eds, "_within_fire_budget", AsyncMock(return_value=True))
    sub = fleet.create_event_subscription(
        S,
        EventSubscriptionCreate(
            source_agent=source, event_type="report.ready", target_message="go"
        ),
        ADMIN,
    )
    event = SimpleNamespace(
        id="e1", source_agent=source, event_type="report.ready", payload=None
    )
    _Loopback.posts = []
    with patch("httpx.AsyncClient", _Loopback):
        asyncio.run(eds.trigger_subscription(sub, event, agent_originated=True))
    return sub, list(_Loopback.posts)


def test_r16_delivery_stops_for_an_unusable_edge_and_keeps_the_subscription(
    fleet, monkeypatch
):
    import services.event_dispatch_service as eds

    fleet.add_agent_permission(S, T, created_by=ADMIN)
    sub, posts = _deliver(fleet, monkeypatch, T)
    assert posts == []
    kept = fleet.get_event_subscription(sub.id)
    assert kept is not None and kept.enabled
    fleet.share_agent(T, BOB, ALICE_EMAIL)  # access returns: delivery resumes
    event = SimpleNamespace(
        id="e2", source_agent=T, event_type="report.ready", payload=None
    )
    with patch("httpx.AsyncClient", _Loopback):
        asyncio.run(eds.trigger_subscription(kept, event, agent_originated=True))
    assert len(_Loopback.posts) == 1


def test_g7_a_usable_subscription_still_delivers(fleet, monkeypatch):
    fleet.add_agent_permission(S, U, created_by=ALICE)
    _, posts = _deliver(fleet, monkeypatch, U)
    assert len(posts) == 1


def test_r17_cross_agent_metrics_need_a_usable_edge(fleet):
    from services import metric_access_service

    fleet.add_agent_permission(S, T, created_by=ADMIN)
    fleet.add_agent_permission(S, U, created_by=ALICE)
    assert metric_access_service.can_read_agent_metrics(S, T) is False
    assert metric_access_service.can_read_agent_metrics(S, U) is True


def test_r17_an_unusable_server_is_dropped_before_ambiguity_is_decided(
    fleet, monkeypatch
):
    """T and U both serve `close_rate`. T is unusable, so U serves it alone —
    not "ambiguous between T and U" — even for an admin viewer who can see T."""
    from services import objective_join_service as svc

    fleet.add_agent_permission(S, T, created_by=ADMIN)
    fleet.add_agent_permission(S, U, created_by=ALICE)
    definition = {"name": "close_rate", "status": "active"}
    monkeypatch.setattr(
        fleet,
        "list_metric_definitions",
        lambda agent, **k: [dict(definition)] if agent in (T, U) else [],
    )
    monkeypatch.setattr(svc, "latest_by_metric", lambda *a, **k: {})
    out = svc.resolve_served_metrics(
        S,
        ["close_rate"],
        can_view=lambda t: True,
        now=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    assert out["close_rate"]["agent"] == U


@pytest.mark.parametrize("via", ["edge", "subscription"])
def test_r18_peer_sources_count_only_usable_edges(fleet, via):
    from db_models import EventSubscriptionCreate
    from services import peer_skill_policy

    if via == "edge":
        fleet.add_agent_permission(S, T, created_by=ADMIN)  # S -> T, alice can't open T
        assert S not in peer_skill_policy.peer_sources(T)
        fleet.share_agent(T, BOB, ALICE_EMAIL)
        assert S in peer_skill_policy.peer_sources(T)
    else:
        fleet.add_agent_permission(T, S, created_by=ADMIN)  # T -> S, bob can't open S
        fleet.create_event_subscription(
            T,
            EventSubscriptionCreate(
                source_agent=S, event_type="report.ready", target_message="go"
            ),
            ADMIN,
        )
        assert S not in peer_skill_policy.peer_sources(T)
        fleet.share_agent(S, ALICE, BOB_EMAIL)
        assert S in peer_skill_policy.peer_sources(T)


def test_r19_the_prompt_names_only_usable_collaborators(fleet):
    from services import platform_prompt_service

    fleet.add_agent_permission(S, T, created_by=ADMIN)
    fleet.add_agent_permission(S, U, created_by=ALICE)
    assert platform_prompt_service._resolve_collaborators(S) == [U]


def test_the_drift_report_leaves_out_edges_that_have_no_effect(fleet, monkeypatch):
    """The admin's upgrade report lists pairs a grant would unblock. For S -> T,
    whose owner cannot open T, a grant restores nothing, so it is not listed;
    S -> U (a usable edge) is."""
    from services import peer_skill_policy
    fleet.add_agent_permission(S, T, created_by=ADMIN)
    fleet.add_agent_permission(S, U, created_by=ALICE)
    fleet.assign_skill(T, "pay-invoice", "admin")
    fleet.assign_skill(U, "pay-invoice", "admin")
    monkeypatch.setattr(fleet, "recent_peer_messages", lambda caller, target, since, limit=500: (
        [{"message": "/pay-invoice 1", "started_at": "2026-11-30T00:00:00Z"}]
        if caller == S and target in (T, U) else []))
    pairs = {(p["caller"], p["target"]) for p in peer_skill_policy.drift_report()["pairs"]}
    assert pairs == {(S, U)}
