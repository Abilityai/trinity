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

- drift check: keep the shared-in mounts the container has; ``strict`` raises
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
