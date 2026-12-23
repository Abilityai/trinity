"""trinity#5380 — a shared-folder owner bound that cannot be read is not a "no".

trinity#4577 bounded every permission edge by its source owner's access to the
target, and the bound fails closed: a read error answers "no". For the use
gates that is right. For the shared-folder accessors "no" removes something:
the start-time drift check read a mounted folder as no longer expected and
recreated the agent without it, and system apply's strict check reported
"restart required" for an answer it never had.

The bound now has two forms. `read_owner_bound` / `read_owner_usable_targets`
raise `OwnerBoundUnreadable` (the read error as its cause); `owner_can_use_edge`
/ `owner_usable_targets` are the gates' forms and still fail closed. The
shared-folder accessors use the read forms, and each caller says what an
unknown means for it:

- drift check: keep the shared-in mounts the container has, except one whose
  permission or Expose is gone; ``strict`` raises
- rebuild: keep the old container's folders the agent still holds the
  permission to and whose source still exposes; without them when that read
  fails too, or when there is no old container (the recovery rebuild)
- create: build without the consumed folders (nothing is mounted yet)
- folder routes: 503
- the permissions read (tab and MCP): ``owner_has_access`` is ``None``

Fixture (real schema via ``db_harness``, SQLite always, PostgreSQL when
``TEST_POSTGRES_URL`` is set): alice owns S (consumes) and U (exposes); bob
owns T. The read error is injected at the owner-bound read only, with the
error types SQLite and PostgreSQL drivers raise through SQLAlchemy.
"""

from __future__ import annotations

import ast
import asyncio
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import psycopg2
import pytest
from fastapi import HTTPException
from sqlalchemy import exc as sa_exc

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
while str(_BACKEND) in sys.path:
    sys.path.remove(str(_BACKEND))
sys.path.insert(0, str(_BACKEND))
_TESTS = str(Path(__file__).resolve().parents[1])
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)

from db_harness import db_backend, seed_agent, seed_user  # noqa: E402,F401
from query_counter import count_queries  # noqa: E402

from models import User  # noqa: E402

pytestmark = pytest.mark.unit

ALICE, BOB = "alice", "bob"
S, U, T = "s-consumer", "u-source", "t-other"
SHARED_IN = "/home/developer/shared-in/"

# What a dropped connection, a locked file or an exhausted pool looks like by
# the time it reaches the owner read, on each backend.
_ERRORS = [
    pytest.param(
        lambda: sa_exc.OperationalError(
            "SELECT agent_ownership", {}, sqlite3.OperationalError("database is locked")
        ),
        id="sqlite-locked",
    ),
    pytest.param(
        lambda: sa_exc.OperationalError(
            "SELECT agent_ownership",
            {},
            psycopg2.OperationalError("server closed the connection unexpectedly"),
        ),
        id="postgres-connection-lost",
    ),
    pytest.param(
        lambda: sa_exc.InterfaceError(
            "SELECT agent_ownership",
            {},
            psycopg2.InterfaceError("connection already closed"),
        ),
        id="postgres-interface",
    ),
    pytest.param(
        lambda: sa_exc.TimeoutError("QueuePool limit of size 5 overflow 10 reached"),
        id="pool-timeout",
    ),
]


def _alice() -> User:
    return User(id=2, username=ALICE, email="alice@example.com", role="user")


@pytest.fixture
def fleet(db_backend):  # noqa: F811 — the harness fixture, by name
    from database import db

    seed_user(1, "admin", role="admin")
    seed_user(2, ALICE, role="user")
    seed_user(3, BOB, role="user")
    seed_agent(S, owner_id=2)
    seed_agent(U, owner_id=2)
    seed_agent(T, owner_id=3)
    db.upsert_shared_folder_config(U, expose_enabled=True)
    db.upsert_shared_folder_config(S, consume_enabled=True)
    db.add_agent_permission(S, U, created_by=ALICE)
    return db


def _break_owner_bound(fleet, monkeypatch, make_error):
    """Make the owner-bound read fail, and nothing else.

    `_recorded_owner` is read by the owner bound alone (single and batch
    form); the drift check's own owner read and the mode read go elsewhere.
    """
    error = make_error()

    def boom(*a, **k):
        raise error

    monkeypatch.setattr(fleet._permission_ops, "_recorded_owner", boom)
    return error


def _cause_chain(e):
    while e is not None:
        yield e
        e = e.__cause__ or e.__context__


def _container(*sources, rw=True):
    return SimpleNamespace(
        attrs={
            "Mounts": [
                {
                    "Destination": f"{SHARED_IN}{s}",
                    "RW": rw,
                    "Type": "volume",
                    "Name": f"agent-{s}-shared",
                }
                for s in sources
            ]
        },
        status="running",
    )


# ---------------------------------------------------------------------------
# The bound: the read forms tell an unknown from a no, the gates do not
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("make_error", _ERRORS)
def test_the_read_forms_raise_with_the_read_error_as_cause(
    fleet, monkeypatch, make_error
):
    from db.permissions import OwnerBoundUnreadable

    error = _break_owner_bound(fleet, monkeypatch, make_error)
    with pytest.raises(OwnerBoundUnreadable) as single:
        fleet._permission_ops.read_owner_bound(S, U)
    assert single.value.__cause__ is error
    with pytest.raises(OwnerBoundUnreadable) as batch:
        fleet.read_owner_usable_targets(S, [U, T])
    assert batch.value.__cause__ is error


def test_the_read_forms_still_answer_yes_and_no(fleet):
    assert fleet._permission_ops.read_owner_bound(S, U) is True
    assert fleet._permission_ops.read_owner_bound(S, T) is False
    assert fleet.read_owner_usable_targets(S, [U, T]) == {U}


@pytest.mark.parametrize("make_error", _ERRORS)
def test_the_use_gates_still_answer_no_on_a_read_error(fleet, monkeypatch, make_error):
    from services.agent_service.permissions import agent_reach_logic

    _break_owner_bound(fleet, monkeypatch, make_error)
    assert fleet.owner_can_use_edge(S, U) is False
    assert fleet.owner_usable_targets(S, [U, T]) == set()
    assert fleet.owner_usable_targets(S, iter([S, U])) == {S}
    # The MCP fence's answer, through the route logic.
    admin = User(id=1, username="admin", role="admin")
    assert agent_reach_logic(S, U, admin)["reachable"] is False


# Every reader of the raising forms (or of `unknown_raises=`), by file. A use
# gate that moved to one would stop failing closed; this list is where that has
# to be decided.
_READ_FORM_CALLERS = {
    "db/permissions.py",  # the bound itself and its gate forms
    "db/shared_folders.py",  # the folder accessors
    "database.py",  # the facade
    "services/agent_service/permissions.py",  # owner_has_access, reported as unknown
}


def test_only_the_named_readers_call_the_raising_forms():
    found = set()
    for path in _BACKEND.rglob("*.py"):
        rel = path.relative_to(_BACKEND).as_posix()
        if rel.startswith(("enterprise/", "tests/")):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr in ("read_owner_bound", "read_owner_usable_targets")
                and isinstance(node.ctx, ast.Load)
            ) or (isinstance(node, ast.keyword) and node.arg == "unknown_raises"):
                found.add(rel)
    assert found == _READ_FORM_CALLERS


# ---------------------------------------------------------------------------
# The accessors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("make_error", _ERRORS)
def test_the_folder_accessors_raise_instead_of_answering_no(
    fleet, monkeypatch, make_error
):
    error = _break_owner_bound(fleet, monkeypatch, make_error)
    with pytest.raises(Exception) as available:
        fleet.get_available_shared_folders(S)
    assert error in list(_cause_chain(available.value))
    with pytest.raises(Exception) as consuming:
        fleet.get_consuming_agents(U)
    assert error in list(_cause_chain(consuming.value))


def test_the_folder_accessors_answer_as_before_when_the_bound_reads(fleet):
    fleet.upsert_shared_folder_config(T, expose_enabled=True)
    fleet.add_agent_permission(S, T, created_by="admin")
    assert fleet.get_available_shared_folders(S) == [U]
    assert fleet.get_available_shared_folders("n-new", owner_username=ALICE) == []
    fleet.add_agent_permission("n-new", U, created_by=ALICE)
    assert fleet.get_available_shared_folders("n-new", owner_username=ALICE) == [U]
    assert fleet.get_consuming_agents(U) == [S]
    assert fleet.get_consuming_agents(T) == []


def test_the_available_folders_read_does_not_grow_with_the_exposing_agents(fleet):
    def expose(first, last):
        for i in range(first, last):
            name = f"x-{i}"
            seed_agent(name, owner_id=2)
            fleet.upsert_shared_folder_config(name, expose_enabled=True)
            fleet.add_agent_permission(S, name, created_by=ALICE)

    expose(0, 1)
    with count_queries() as small:
        few = fleet.get_available_shared_folders(S)
    expose(1, 6)
    with count_queries() as large:
        many = fleet.get_available_shared_folders(S)
    assert len(many) == len(few) + 5
    assert large.count == small.count, large.report()


# ---------------------------------------------------------------------------
# The callers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("make_error", _ERRORS)
def test_the_drift_check_keeps_a_mounted_folder_it_cannot_check(
    fleet, monkeypatch, make_error
):
    from services.agent_service import helpers

    monkeypatch.setattr(helpers, "volume_get", AsyncMock(return_value=object()))
    live = _container(U)
    # The bound reads: the folder is expected, mounted rw, nothing to do.
    assert asyncio.run(helpers.check_shared_folder_mounts_match(live, S)) is True
    _break_owner_bound(fleet, monkeypatch, make_error)
    # It does not: still no recreate, so the folder stays.
    assert asyncio.run(helpers.check_shared_folder_mounts_match(live, S)) is True


def test_the_drift_check_still_drops_a_folder_whose_edge_is_gone(fleet, monkeypatch):
    from services.agent_service import helpers

    monkeypatch.setattr(helpers, "volume_get", AsyncMock(return_value=object()))
    fleet.remove_agent_permission(S, U)
    assert (
        asyncio.run(helpers.check_shared_folder_mounts_match(_container(U), S)) is False
    )


@pytest.mark.parametrize("make_error", _ERRORS)
def test_the_strict_drift_check_raises_instead_of_reporting_a_restart(
    fleet, monkeypatch, make_error
):
    from services.agent_service import helpers

    monkeypatch.setattr(helpers, "volume_get", AsyncMock(return_value=object()))
    error = _break_owner_bound(fleet, monkeypatch, make_error)
    with pytest.raises(Exception) as raised:
        asyncio.run(
            helpers.check_shared_folder_mounts_match(_container(U), S, strict=True)
        )
    assert error in list(_cause_chain(raised.value))


def test_the_create_path_builds_without_the_folders_and_says_so(
    fleet, monkeypatch, caplog
):
    from services.agent_service import crud
    from models import AgentConfig

    new = "n-new"
    fleet.upsert_shared_folder_config(new, consume_enabled=True)
    fleet.add_agent_permission(new, U, created_by=ALICE)
    monkeypatch.setattr(crud, "volume_get", AsyncMock(return_value=object()))
    error = sa_exc.OperationalError(
        "SELECT users", {}, sqlite3.OperationalError("database is locked")
    )

    def boom(*a, **k):
        raise error

    # The create path passes the creator, so the bound reads the creator's user.
    monkeypatch.setattr(fleet._permission_ops._user_ops, "get_user_by_username", boom)
    volumes: dict = {}
    config = AgentConfig(name=new)
    with caplog.at_level("WARNING", logger=crud.logger.name):
        asyncio.run(
            crud._shared_folder_mounts(config, volumes, None, owner_username=ALICE)
        )
    assert volumes == {}
    assert "#5380" in caplog.text and "database is locked" in caplog.text


@pytest.mark.parametrize("make_error", _ERRORS)
def test_the_folder_routes_answer_503(fleet, monkeypatch, make_error):
    from services.agent_service import folders

    monkeypatch.setattr(folders, "get_agent_container", lambda n: _container(U))
    monkeypatch.setattr(folders, "container_reload", AsyncMock())
    _break_owner_bound(fleet, monkeypatch, make_error)
    admin = User(id=1, username="admin", role="admin")
    for call in (
        lambda: folders.get_agent_folders_logic(S, admin),
        lambda: folders.get_available_shared_folders_logic(S, admin),
        lambda: folders.get_folder_consumers_logic(U, admin),
    ):
        with pytest.raises(HTTPException) as raised:
            asyncio.run(call())
        assert raised.value.status_code == 503


@pytest.mark.parametrize("strict", [False, True], ids=["tab", "mcp-strict"])
@pytest.mark.parametrize("make_error", _ERRORS)
def test_the_permissions_read_reports_the_owner_access_as_unknown(
    fleet, monkeypatch, make_error, strict
):
    from services.agent_service import helpers, permissions as perms

    running = {S: "running", U: "running"}
    monkeypatch.setattr(
        perms, "get_agent_container", lambda n: MagicMock() if n in running else None
    )
    monkeypatch.setattr(perms, "agent_container_states", lambda: dict(running))
    monkeypatch.setattr(
        helpers,
        "list_all_agents_fast",
        lambda: [{"name": n, "status": s} for n, s in running.items()],
    )
    before = asyncio.run(perms.get_agent_permissions_logic(S, _alice(), strict=strict))
    assert {r["name"]: r["owner_has_access"] for r in before["available_agents"]} == {
        U: True
    }
    _break_owner_bound(fleet, monkeypatch, make_error)
    out = asyncio.run(perms.get_agent_permissions_logic(S, _alice(), strict=strict))
    assert [r["name"] for r in out["permitted_agents"]] == [U]
    assert {r["name"]: r["owner_has_access"] for r in out["available_agents"]} == {
        U: None
    }


# ---------------------------------------------------------------------------
# The rebuild: a container rebuilt while the bound cannot be read keeps the
# folders it had for which the permission still holds and the source still
# exposes, and only those
# ---------------------------------------------------------------------------
#
# Every rebuild goes through `recreate_container_with_updated_config` and its
# tail. The MCP-key rotation and the repository binding rebuild a running agent
# without the start-time drift check, and the system agent's key re-bake
# rebuilds for its key whatever that check said. The tail is where the
# shared-folder decision is made for them.

_OLD_ENV = ["AGENT_NAME=x"]


def _old(agent, *mounts):
    """The container a rebuild replaces: its workspace and its shared-in mounts,
    as Docker lists them (``(source, rw)``)."""
    return SimpleNamespace(
        status="running",
        short_id="cafe1234",
        attrs={
            "Image": "sha256:old",
            "Config": {
                "Env": list(_OLD_ENV),
                "Labels": {"trinity.ssh-port": "2222"},
                "Image": "trinity-agent-base:latest",
            },
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": f"agent-{agent}-workspace",
                    "Destination": "/home/developer",
                    "RW": True,
                }
            ]
            + [
                {
                    "Type": "volume",
                    "Name": f"agent-{s}-shared",
                    "Destination": f"{SHARED_IN}{s}",
                    "RW": rw,
                }
                for s, rw in mounts
            ],
        },
    )


@pytest.fixture
def rebuild(fleet, monkeypatch):
    """The real rebuild (`recreate_container_with_updated_config` and its tail)
    against the real schema; Docker and the env sources are doubles. ``runs``
    collects the volumes of every container the tail starts; ``drift_checks``
    records any start-time drift check made on the way."""
    from services.agent_service import helpers, lifecycle

    runs: list = []
    drift_checks: list = []

    async def _run(image, **kw):
        runs.append(dict(kw.get("volumes") or {}))
        return SimpleNamespace(
            status="running",
            name=kw.get("name"),
            attrs={
                "Mounts": [
                    {
                        "Type": "volume",
                        "Name": vol,
                        "Destination": spec["bind"],
                        "RW": spec["mode"] == "rw",
                    }
                    for vol, spec in (kw.get("volumes") or {}).items()
                ]
            },
        )

    real_check = helpers.check_shared_folder_mounts_match

    async def _spy_check(container, agent_name, **kw):
        drift_checks.append(agent_name)
        return await real_check(container, agent_name, **kw)

    for mod in (helpers, lifecycle):
        monkeypatch.setattr(mod, "check_shared_folder_mounts_match", _spy_check, raising=False)
    monkeypatch.setattr(lifecycle, "containers_run", _run)
    monkeypatch.setattr(lifecycle, "container_stop", AsyncMock())
    monkeypatch.setattr(lifecycle, "container_remove", AsyncMock())
    monkeypatch.setattr(lifecycle, "volume_get", AsyncMock(return_value=object()))
    monkeypatch.setattr(lifecycle, "volume_create", AsyncMock())
    monkeypatch.setattr(lifecycle, "validate_base_image", MagicMock())
    monkeypatch.setattr(
        lifecycle, "image_get", AsyncMock(return_value=MagicMock(labels={}))
    )
    monkeypatch.setattr(lifecycle, "get_anthropic_api_key", lambda: "")
    monkeypatch.setattr(lifecycle, "get_agent_full_capabilities", lambda: False)
    monkeypatch.setattr(
        lifecycle, "get_agent_default_resources", lambda: {"cpu": "2", "memory": "4g"}
    )
    monkeypatch.setattr(lifecycle, "derive_agent_token", lambda name: f"tok-{name}")
    monkeypatch.setattr(lifecycle, "_apply_git_env_from_db", lambda *a, **k: None)
    monkeypatch.setattr(lifecycle, "_git_token_coverage", AsyncMock(return_value=False))
    monkeypatch.setattr(lifecycle, "reserve_port_for_recreate", lambda *a, **k: None)
    monkeypatch.setattr(lifecycle, "_warn_if_pilot_without_key", lambda *a, **k: None)
    from services import skill_gate_service

    monkeypatch.setattr(skill_gate_service, "spawn_gate_marker_sync", lambda name: None)
    monkeypatch.delenv("AGENT_TOOL_STALL_LIMIT_S", raising=False)
    monkeypatch.delenv("AGENT_IDLE_FINALIZE_S", raising=False)
    return SimpleNamespace(db=fleet, runs=runs, drift_checks=drift_checks)


def _shared_in(volumes):
    """``{source: mode}`` for the shared-in mounts of one started container."""
    return {
        spec["bind"][len(SHARED_IN):]: spec["mode"]
        for spec in volumes.values()
        if spec["bind"].startswith(SHARED_IN)
    }


def _ended_share_world(fleet):
    """Bob's T exposes and is shared with alice; S holds the permission to it
    and mounts it read-only. Then bob ends the share, which removes the
    permission in the same step (core-agent.md §9.3 FR-3)."""
    from db_harness import _engine
    from sqlalchemy import text

    with _engine().begin() as conn:
        conn.execute(
            text("UPDATE users SET email = :e WHERE username = :u"),
            {"e": "alice@example.com", "u": ALICE},
        )
    fleet.upsert_shared_folder_config(T, expose_enabled=True)
    assert fleet.share_agent(T, BOB, "alice@example.com")
    fleet.add_agent_permission(S, T, created_by=ALICE)
    from services.agent_service.helpers import consumed_shared_folders

    assert dict(consumed_shared_folders(S)) == {U: "rw", T: "ro"}
    fleet.unshare_agent_withdrawing_edges(T, BOB, "alice@example.com")
    assert not fleet.is_agent_permitted(S, T)


@pytest.mark.parametrize("make_error", _ERRORS)
def test_a_rebuild_keeps_a_folder_it_still_holds_the_permission_to(
    rebuild, monkeypatch, make_error, caplog
):
    from services.agent_service import lifecycle

    _break_owner_bound(rebuild.db, monkeypatch, make_error)
    with caplog.at_level("WARNING", logger=lifecycle.logger.name):
        asyncio.run(
            lifecycle.recreate_container_with_updated_config(S, _old(S, (U, False)), ALICE)
        )
    (volumes,) = rebuild.runs
    # Kept as it was mounted: the mode cannot be read either.
    assert _shared_in(volumes) == {U: "ro"}
    assert volumes[f"agent-{U}-shared"]["bind"] == f"{SHARED_IN}{U}"
    assert volumes[f"agent-{S}-workspace"]["bind"] == "/home/developer"
    assert "#5380" in caplog.text and "keeping" in caplog.text


def test_a_rebuild_does_not_add_a_folder_the_old_container_did_not_have(
    rebuild, monkeypatch
):
    from services.agent_service import lifecycle

    _break_owner_bound(rebuild.db, monkeypatch, _ERRORS[0].values[0])
    asyncio.run(lifecycle.recreate_container_with_updated_config(S, _old(S), ALICE))
    (volumes,) = rebuild.runs
    assert _shared_in(volumes) == {}


def test_a_rebuild_keeps_nothing_of_a_source_that_stopped_exposing(
    rebuild, monkeypatch
):
    from services.agent_service import lifecycle

    rebuild.db.upsert_shared_folder_config(U, expose_enabled=False)
    rebuild.db.upsert_shared_folder_config(T, expose_enabled=True)
    rebuild.db.add_agent_permission(S, T, created_by="admin")
    _break_owner_bound(rebuild.db, monkeypatch, _ERRORS[0].values[0])
    asyncio.run(
        lifecycle.recreate_container_with_updated_config(
            S, _old(S, (U, True), (T, False)), ALICE
        )
    )
    (volumes,) = rebuild.runs
    assert _shared_in(volumes) == {T: "ro"}


@pytest.mark.parametrize("make_error", _ERRORS)
def test_a_folder_whose_share_ended_is_not_put_back_and_the_sweep_is_done(
    rebuild, monkeypatch, make_error
):
    """The sweep rebuilds a consumer whose share ended through the start path:
    the drift check, then the rebuild. With the bound unreadable, the drift
    check must still see the ended share's mount as drift, and the rebuild must
    not carry it forward; otherwise the sweep records `not_applied` and comes
    back until it gives up."""
    from services import shared_folder_mount_sweep as sweep
    from services.agent_service import helpers, lifecycle

    _ended_share_world(rebuild.db)
    live = _old(S, (U, True), (T, False))
    assert not sweep._no_ended_share_left(S, live)  # the sweep would rebuild S

    _break_owner_bound(rebuild.db, monkeypatch, make_error)
    monkeypatch.setattr(helpers, "volume_get", AsyncMock(return_value=object()))
    assert asyncio.run(helpers.check_shared_folder_mounts_match(live, S)) is False
    asyncio.run(lifecycle.recreate_container_with_updated_config(S, live, ALICE))
    (volumes,) = rebuild.runs
    assert _shared_in(volumes) == {U: "rw"}
    rebuilt = SimpleNamespace(
        attrs={
            "Mounts": [
                {"Destination": spec["bind"], "Name": vol, "RW": spec["mode"] == "rw"}
                for vol, spec in volumes.items()
            ]
        }
    )
    # What the sweep reads after the start: applied, so `rebuilt`, not retried.
    assert sweep._no_ended_share_left(S, rebuilt)
    # And the next start does not rebuild it again while the fault lasts.
    assert asyncio.run(helpers.check_shared_folder_mounts_match(rebuilt, S)) is True


def _break_permissions_read(fleet, monkeypatch):
    """Make the permission read the kept-folders rule makes fail as well (the
    accessor reads the edges through its own operations object first)."""

    def boom(*a, **k):
        raise sa_exc.OperationalError(
            "SELECT agent_permissions", {}, sqlite3.OperationalError("disk I/O error")
        )

    monkeypatch.setattr(fleet, "get_permitted_agents", boom)


def test_the_drift_check_keeps_the_mounts_when_the_permissions_cannot_be_read_either(
    fleet, monkeypatch
):
    from services.agent_service import helpers

    monkeypatch.setattr(helpers, "volume_get", AsyncMock(return_value=object()))
    # S mounts T without holding the permission to it: drift, when that reads.
    live = _container(U, T)
    _break_owner_bound(fleet, monkeypatch, _ERRORS[0].values[0])
    assert asyncio.run(helpers.check_shared_folder_mounts_match(live, S)) is False
    _break_permissions_read(fleet, monkeypatch)
    # When it does not, nothing is known, so nothing is drift (#2196).
    assert asyncio.run(helpers.check_shared_folder_mounts_match(live, S)) is True


def test_a_rebuild_whose_permission_read_fails_too_builds_without_folders(
    rebuild, monkeypatch, caplog
):
    from services.agent_service import lifecycle

    _break_owner_bound(rebuild.db, monkeypatch, _ERRORS[0].values[0])
    _break_permissions_read(rebuild.db, monkeypatch)
    with caplog.at_level("WARNING", logger=lifecycle.logger.name):
        asyncio.run(
            lifecycle.recreate_container_with_updated_config(S, _old(S, (U, True)), ALICE)
        )
    (volumes,) = rebuild.runs
    assert _shared_in(volumes) == {}
    assert "#5380" in caplog.text and "disk I/O error" in caplog.text
    assert "without consumed shared folders" in caplog.text


def test_the_recovery_rebuild_has_no_old_container_and_builds_without_folders(
    rebuild, monkeypatch, caplog
):
    from services.agent_service import lifecycle

    _break_owner_bound(rebuild.db, monkeypatch, _ERRORS[0].values[0])
    with caplog.at_level("WARNING", logger=lifecycle.logger.name):
        asyncio.run(
            lifecycle._provision_folders_and_run_agent_container(
                S,
                image="trinity-agent-base:latest",
                env_vars={},
                labels={},
                base_volumes={},
                ssh_port=2222,
                cpu="2",
                memory="4g",
                full_capabilities=False,
            )
        )
    (volumes,) = rebuild.runs
    assert _shared_in(volumes) == {}
    assert "#5380" in caplog.text and "without consumed shared folders" in caplog.text


# --- the rebuilds that a kept-mounts drift verdict does not stop ------------


def test_the_mcp_key_rotation_rebuild_keeps_the_folder(rebuild, monkeypatch):
    from services import agent_mcp_key_service as svc

    monkeypatch.setattr(svc, "get_agent_container", lambda name: None)
    _break_owner_bound(rebuild.db, monkeypatch, _ERRORS[1].values[0])
    asyncio.run(
        svc._recreate_with_env(S, _old(S, (U, True)), {"TRINITY_MCP_API_KEY": "trinity_mcp_new"})
    )
    (volumes,) = rebuild.runs
    assert _shared_in(volumes) == {U: "rw"}
    assert rebuild.drift_checks == []


def test_the_repository_binding_rebuild_keeps_the_folder(rebuild, monkeypatch):
    from services import agent_runtime_state, git_service
    from services.agent_service import fork_to_own as f2o
    from services.agent_service import repo_binding as rb

    live = _old(S, (U, True))
    config = SimpleNamespace(
        agent_name=S, github_repo="example/old", working_branch="main",
        source_branch="main", source_mode=True, auto_sync_enabled=False,
    )

    async def _classify(agent_name, destination_repo):
        return config, live, "main", False

    async def _rebind(**kw):
        return git_service.RebindResult(True, "done", branch="main")

    monkeypatch.setattr(rb, "_classify", _classify)
    monkeypatch.setattr(rb, "_refuse_if_destination_bound_elsewhere", lambda *a: None)
    monkeypatch.setattr(f2o, "validate_destination_pat", AsyncMock(return_value="alice"))
    monkeypatch.setattr(
        f2o, "inspect_or_create_destination_repo",
        AsyncMock(return_value=f2o.DestinationState("created", [])),
    )
    monkeypatch.setattr(git_service, "rebind_origin_and_push", _rebind)
    monkeypatch.setattr(rebuild.db, "rebind_git_config", lambda *a, **k: True)
    monkeypatch.setattr(rebuild.db, "set_agent_github_pat", lambda *a, **k: True)
    monkeypatch.setattr(agent_runtime_state, "clear_agent_breakers", lambda name: None)
    import services.github_service as gh

    monkeypatch.setattr(gh, "GitHubService", lambda pat: MagicMock())
    _break_owner_bound(rebuild.db, monkeypatch, _ERRORS[2].values[0])
    out = asyncio.run(
        rb.bind_agent_to_own_repo(
            agent_name=S, destination_repo="example/new", user_pat="placeholder-pat",
            private=True, owner_username=ALICE,
        )
    )
    assert out.recreated is True
    (volumes,) = rebuild.runs
    assert _shared_in(volumes) == {U: "rw"}
    assert rebuild.drift_checks == []


def test_the_system_agent_key_rebake_keeps_the_folder(rebuild, monkeypatch):
    import contextlib

    from db.agents import SYSTEM_AGENT_NAME
    from services import agent_mcp_key_service as svc

    seed_agent(SYSTEM_AGENT_NAME, owner_id=1)
    rebuild.db.upsert_shared_folder_config(SYSTEM_AGENT_NAME, consume_enabled=True)
    rebuild.db.add_agent_permission(SYSTEM_AGENT_NAME, U, created_by="admin")

    @contextlib.contextmanager
    def _lock(name):
        yield True

    new_key = SimpleNamespace(api_key="trinity_mcp_new", id="k-new", key_prefix="trinity_mcp_n")
    monkeypatch.setattr(svc, "_try_regen_lock", _lock)
    monkeypatch.setattr(rebuild.db, "list_active_agent_key_ids", lambda *a, **k: [])
    monkeypatch.setattr(rebuild.db, "create_agent_mcp_api_key", lambda *a, **k: new_key)
    monkeypatch.setattr(rebuild.db, "delete_superseded_agent_keys", lambda *a, **k: 0)
    monkeypatch.setattr(svc, "get_agent_container", lambda name: None)
    monkeypatch.setattr(svc, "_new_key_is_live", AsyncMock(return_value=True))
    monkeypatch.setattr(svc.platform_audit_service, "log", AsyncMock())
    import utils.admin_identity as admin_identity

    monkeypatch.setattr(admin_identity, "admin_username", lambda: "admin")
    _break_owner_bound(rebuild.db, monkeypatch, _ERRORS[3].values[0])
    stopped = _old(SYSTEM_AGENT_NAME, (U, True))
    stopped.status = "exited"
    assert asyncio.run(svc.rebake_system_agent_key(stopped)) is True
    (volumes,) = rebuild.runs
    assert _shared_in(volumes) == {U: "rw"}
