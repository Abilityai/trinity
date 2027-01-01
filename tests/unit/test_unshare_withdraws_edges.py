"""Ending a share withdraws the permission edges that rested on it
(core-agent.md §9.3 FR-3).

When a share on agent A is removed, every edge X -> A whose source X is owned
by that account goes in the same transaction, with its per-skill grants,
unless the account can still open A. Every reader of the edge then answers no:
the shared-folder mount rule, event delivery, metric reads and the reach
endpoint. The audit row names the withdrawn edges, and both share-ending
routes hand the agents that lost an edge to the shared-folder sweep, which
rebuilds a running one once it is idle (test_shared_folder_mount_convergence).

Real database through ``db_harness``; Docker and the audit sink are doubles.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.unit

_TESTS = Path(__file__).resolve().parent.parent
_BACKEND = _TESTS.parent / "src" / "backend"
for _p in (_TESTS, _BACKEND):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from db_harness import db_backend  # noqa: E402,F401

TARGET = "target-agent"
OTHER_TARGET = "second-target"
MINE = "person-agent"
MINE_TOO = "person-second-agent"
THEIRS = "colleague-agent"
ADMINS = "admin-agent"
PERSON_EMAIL = "person@example.com"


def _user(db, username, role="creator"):
    from db_models import UserCreate
    db.create_user(UserCreate(username=username, role=role, email=f"{username}@example.com"))


def _person(db, username):
    from models import User
    u = db.get_user_by_username(username)
    return User(id=u["id"], username=username, email=u["email"], role=u["role"])


@pytest.fixture
def world(db_backend):
    """`person` holds a share on TARGET and owns two agents with edges to it;
    a colleague (also sharing) and an admin hold edges to it too."""
    from database import db
    for name, role in (("owner", "creator"), ("person", "creator"),
                       ("colleague", "creator"), ("boss", "admin")):
        _user(db, name, role)
    db.register_agent_owner(TARGET, "owner")
    db.register_agent_owner(OTHER_TARGET, "owner")
    for agent, owner in ((MINE, "person"), (MINE_TOO, "person"),
                         (THEIRS, "colleague"), (ADMINS, "boss")):
        db.register_agent_owner(agent, owner)
    assert db.share_agent(TARGET, "owner", PERSON_EMAIL)
    assert db.share_agent(OTHER_TARGET, "owner", PERSON_EMAIL)
    assert db.share_agent(TARGET, "owner", "colleague@example.com")
    for src in (MINE, MINE_TOO, THEIRS, ADMINS):
        db.add_agent_permission(src, TARGET, "seed")
    db.add_agent_permission(MINE, OTHER_TARGET, "seed")
    db.grant_peer_skill(MINE, TARGET, "some-skill", "boss")
    db.grant_peer_skill(MINE, OTHER_TARGET, "some-skill", "boss")
    return db


# --- FR-3: the database ----------------------------------------------------------

def test_removing_a_share_withdraws_the_edges_from_that_persons_agents(world):
    removed, withdrawn = world.unshare_agent_withdrawing_edges(TARGET, "owner", PERSON_EMAIL)
    assert removed is True
    assert sorted(withdrawn) == [MINE, MINE_TOO]
    assert not world.is_agent_permitted(MINE, TARGET)
    assert not world.is_agent_permitted(MINE_TOO, TARGET)
    assert world.granted_peer_skills(MINE, TARGET) == set()


def test_edges_that_rest_on_other_authority_stay(world):
    world.unshare_agent_withdrawing_edges(TARGET, "owner", PERSON_EMAIL)
    assert world.is_agent_permitted(MINE, OTHER_TARGET)       # another agent's share
    assert world.granted_peer_skills(MINE, OTHER_TARGET) == {"some-skill"}
    assert world.is_agent_permitted(THEIRS, TARGET)           # another person's share
    assert world.is_agent_permitted(ADMINS, TARGET)           # an admin's agent


def test_the_plain_unshare_withdraws_too_and_keeps_its_answer(world):
    assert world.unshare_agent(TARGET, "owner", PERSON_EMAIL) is True
    assert not world.is_agent_permitted(MINE, TARGET)
    assert world.unshare_agent(TARGET, "owner", PERSON_EMAIL) is False


def test_an_admin_whose_share_is_removed_keeps_the_edges(world):
    assert world.share_agent(TARGET, "owner", "boss@example.com")
    removed, withdrawn = world.unshare_agent_withdrawing_edges(TARGET, "owner", "boss@example.com")
    assert removed is True and withdrawn == []
    assert world.is_agent_permitted(ADMINS, TARGET)


def test_a_refused_unshare_withdraws_nothing(world):
    removed, withdrawn = world.unshare_agent_withdrawing_edges(TARGET, "colleague", PERSON_EMAIL)
    assert (removed, withdrawn) == (False, [])
    assert world.is_agent_permitted(MINE, TARGET)


def test_a_deleted_agent_loses_its_edge_too_and_recovery_does_not_restore_it(world):
    assert world.delete_agent_ownership(MINE_TOO)
    removed, withdrawn = world.unshare_agent_withdrawing_edges(TARGET, "owner", PERSON_EMAIL)
    assert removed is True and MINE_TOO in withdrawn
    assert world.recover_agent_ownership(MINE_TOO)
    assert not world.is_agent_permitted(MINE_TOO, TARGET)


def test_the_agents_own_owner_keeps_the_edges_when_a_share_to_them_ends(world):
    # An admin shared the agent with its own owner; ending that share takes
    # nothing from the owner, who still opens the agent by owning it.
    world.register_agent_owner("owner-agent", "owner")
    world.add_agent_permission("owner-agent", TARGET, "owner")
    assert world.share_agent(TARGET, "boss", "owner@example.com")
    removed, withdrawn = world.unshare_agent_withdrawing_edges(TARGET, "boss", "owner@example.com")
    assert removed is True and withdrawn == []
    assert world.is_agent_permitted("owner-agent", TARGET)


def test_sharing_again_does_not_restore_the_edges(world):
    world.unshare_agent_withdrawing_edges(TARGET, "owner", PERSON_EMAIL)
    assert world.share_agent(TARGET, "owner", PERSON_EMAIL)
    assert not world.is_agent_permitted(MINE, TARGET)


# --- FR-3: every reader of the edge answers no -----------------------------------

def test_every_edge_reader_answers_no_after_the_share_ends(world, monkeypatch):
    from services.metric_access_service import can_read_agent_metrics
    from services.event_dispatch_service import _subscription_still_permitted
    from services.agent_service import permissions as perm
    from services.agent_service import helpers as h

    world.upsert_shared_folder_config(TARGET, expose_enabled=True)
    world.upsert_shared_folder_config(MINE, consume_enabled=True)
    sub = SimpleNamespace(subscriber_agent=MINE, source_agent=TARGET, id="s")
    assert can_read_agent_metrics(MINE, TARGET)
    assert _subscription_still_permitted(sub)
    assert h.consumed_shared_folders(MINE) == [(TARGET, "ro")]

    world.unshare_agent_withdrawing_edges(TARGET, "owner", PERSON_EMAIL)

    assert not can_read_agent_metrics(MINE, TARGET)
    assert not _subscription_still_permitted(sub)
    assert h.consumed_shared_folders(MINE) == []
    assert perm.agent_reach_logic(MINE, TARGET, _person(world, "person"))["reachable"] is False


def test_a_share_holder_can_still_grant_a_call_edge_and_mounts_read_only(world, monkeypatch):
    from services.agent_service import permissions as perm
    from services.agent_service import helpers as h
    monkeypatch.setattr(perm, "get_agent_container", lambda n: object())
    world.remove_agent_permission(MINE, TARGET)
    world.upsert_shared_folder_config(TARGET, expose_enabled=True)
    world.upsert_shared_folder_config(MINE, consume_enabled=True)
    asyncio.run(perm.add_agent_permission_logic(MINE, TARGET, _person(world, "person"), MagicMock()))
    assert world.is_agent_permitted(MINE, TARGET)
    assert h.consumed_shared_folders(MINE) == [(TARGET, "ro")]


# --- FR-3: both routes name the withdrawn edges and hand them to the sweep ---------

def _request(path):
    return SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"),
                           scope={"path": path}, state=SimpleNamespace(request_id="r"))


@pytest.fixture
def route(world, monkeypatch):
    from routers import sharing
    from services import shared_folder_mount_sweep
    audit = AsyncMock()
    spawned = []
    monkeypatch.setattr(sharing.platform_audit_service, "log", audit)
    monkeypatch.setattr(sharing, "get_agent_container", lambda n: object())
    monkeypatch.setattr(sharing, "manager", None)
    monkeypatch.setattr(shared_folder_mount_sweep, "note_withdrawn",
                        lambda agents: spawned.append(sorted(agents)))
    return SimpleNamespace(mod=sharing, audit=audit, spawned=spawned, owner=_person(world, "owner"))


def test_the_unshare_route_audits_the_withdrawn_edges(world, route):
    asyncio.run(route.mod.unshare_agent_endpoint(
        TARGET, PERSON_EMAIL, _request("/x"), route.owner))
    details = route.audit.await_args.kwargs["details"]
    assert details["removed_email"] == PERSON_EMAIL
    assert sorted(details["withdrawn_edges"]) == [MINE, MINE_TOO]
    assert route.spawned == [[MINE, MINE_TOO]]


def test_revoking_a_client_withdraws_and_audits_the_edges(world, route, monkeypatch):
    from services import client_roster_service
    monkeypatch.setattr(client_roster_service, "_find_client",
                        lambda a, c, i: {"verified_email": PERSON_EMAIL})
    body = SimpleNamespace(channel="telegram", client_id="1")
    out = asyncio.run(route.mod.revoke_channel_client_endpoint(
        TARGET, body, _request("/x"), route.owner))
    # The answer to the agent's owner keeps its shape and names none of the
    # client's own agents; the audit row and the sweep get them.
    assert set(out) == {"agent_name", "channel", "client_id", "email"}
    assert MINE not in str(out) and MINE_TOO not in str(out)
    assert not world.is_agent_permitted(MINE, TARGET)
    details = route.audit.await_args.kwargs["details"]
    assert sorted(details["withdrawn_edges"]) == [MINE, MINE_TOO]
    assert route.spawned == [[MINE, MINE_TOO]]


def test_a_share_with_nothing_resting_on_it_starts_no_convergence(world, route):
    asyncio.run(route.mod.unshare_agent_endpoint(
        TARGET, "colleague@example.com", _request("/x"), route.owner))
    # The colleague's agent held an edge, so that one is withdrawn ...
    assert route.spawned == [[THEIRS]]
    route.spawned.clear()
    assert world.share_agent(TARGET, "owner", "nobody@example.com")
    asyncio.run(route.mod.unshare_agent_endpoint(
        TARGET, "nobody@example.com", _request("/x"), route.owner))
    # ... and an address with no agents withdraws nothing and rebuilds nothing.
    assert route.spawned == []
    assert route.audit.await_args.kwargs["details"]["withdrawn_edges"] == []
