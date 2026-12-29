"""A renamed agent keeps its shared and public files (#1669).

Docker cannot rename a volume, so a rename leaves an agent's volumes under the
old name. The rebuild that follows every rename dropped the shared-out and
public mounts and re-added them under the NEW name: fresh, empty volumes. The
files sat in a volume nothing mounted, and agents reading the shared folder saw
it empty.

These tests rename agents in a real database and drive the real rebuild. Docker
is a small fake that keeps what each volume holds, so a test can ask what the
agent sees in its folder.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import docker
import pytest

from db_harness import db_backend, run as _hrun  # noqa: F401

pytestmark = pytest.mark.unit

SHARED_OUT = "/home/developer/shared-out"
PUBLIC = "/home/developer/public"


class FakeDocker:
    def __init__(self):
        self.volumes: dict = {}      # name -> {"labels": {...}, "files": set()}
        self.containers: dict = {}   # agent -> container
        self.inspected: list = []
        self.down = False

    async def volume_get(self, name):
        self.inspected.append(name)
        if self.down:
            raise docker.errors.APIError("daemon unreachable")
        if name not in self.volumes:
            raise docker.errors.NotFound(name)
        return SimpleNamespace(name=name)

    async def container_remove(self, container):
        self.containers.pop(container.name.removeprefix("agent-"), None)

    async def volume_create(self, name, labels):
        self.volumes[name] = {"labels": labels, "files": set()}

    async def containers_run(self, image, **kw):
        if "name" not in kw:
            return b""    # the chown helper
        return self.put(kw["name"].removeprefix("agent-"),
                        {spec["bind"]: vol for vol, spec in kw["volumes"].items()})

    def put(self, agent, mounts):
        for vol in mounts.values():
            self.volumes.setdefault(vol, {"labels": {}, "files": set()})
        c = SimpleNamespace(
            name=f"agent-{agent}", status="exited", labels={},
            attrs={"Config": {"Env": [f"AGENT_NAME={agent}"], "Image": "trinity-agent-base:latest",
                              "Labels": {"trinity.ssh-port": "2222"}},
                   "HostConfig": {"RestartPolicy": {}},
                   "Mounts": [{"Type": "volume", "Name": v, "Destination": d, "RW": True}
                              for d, v in mounts.items()]})
        self.containers[agent] = c
        return c

    def source(self, agent, dest):
        return next((m["Name"] for m in self.containers[agent].attrs["Mounts"]
                     if m["Destination"] == dest), None)

    def files(self, agent, dest):
        return self.volumes[self.source(agent, dest)]["files"]


@pytest.fixture()
def world(db_backend, monkeypatch):  # noqa: F811
    from database import db
    from services import docker_service
    from services.agent_service import folder_volumes, helpers, lifecycle as lc

    fake = FakeDocker()
    exposing, consuming, public = set(), {}, set()
    for mod in (lc, helpers, folder_volumes):
        monkeypatch.setattr(mod, "volume_get", fake.volume_get)
    monkeypatch.setattr(lc, "volume_create", fake.volume_create)
    monkeypatch.setattr(lc, "containers_run", fake.containers_run)
    monkeypatch.setattr(lc, "agent_volume_labels",
                        lambda base, platform: {"trinity.agent-name": base, "trinity.platform": platform})
    monkeypatch.setattr(docker_service, "get_agent_container", lambda n: fake.containers.get(n))
    monkeypatch.setattr(lc, "container_stop", AsyncMock())
    monkeypatch.setattr(lc, "container_remove", fake.container_remove)
    monkeypatch.setattr(lc, "image_get", AsyncMock(return_value=SimpleNamespace(labels={})))
    monkeypatch.setattr(lc, "validate_base_image", lambda image: None)
    monkeypatch.setattr(lc, "get_agent_full_capabilities", lambda: False)
    monkeypatch.setattr(lc, "get_agent_default_resources", lambda: {"cpu": "2", "memory": "4g"})
    monkeypatch.setattr(lc, "_git_token_coverage", AsyncMock(return_value=False))

    # Who shares what is not under test; where the files are is.
    stub = MagicMock()
    stub.get_volume_base_pin.side_effect = db.get_volume_base_pin
    stub.get_public_volume_name.side_effect = db.get_public_volume_name
    stub.get_shared_volume_name.side_effect = db.get_shared_volume_name
    stub.get_shared_mount_path.side_effect = db.get_shared_mount_path
    stub.get_public_mount_path.return_value = PUBLIC
    stub.get_shared_folder_config.side_effect = lambda n: SimpleNamespace(
        expose_enabled=n in exposing, consume_enabled=n in consuming)
    stub.get_available_shared_folders.side_effect = lambda n: consuming.get(n, [])
    stub.get_file_sharing_enabled.side_effect = lambda n: n in public
    for name in ("get_agent_subscription_id", "get_resource_limits", "get_guardrails_config",
                 "get_agent_github_pat", "get_git_config"):
        getattr(stub, name).return_value = None
    monkeypatch.setattr(lc, "db", stub)
    monkeypatch.setattr(helpers, "db", stub)

    class World:
        docker = fake
        check = staticmethod(lambda agent: asyncio.run(
            helpers.check_shared_folder_mounts_match(fake.containers[agent], agent)))

        @staticmethod
        def agent(name, *, expose=False, share=False, consume=None, mounts=None):
            _hrun("INSERT INTO agent_ownership (agent_name, owner_id, created_at) "
                  "VALUES (:n, 1, '2026-01-01T00:00:00Z')", n=name)
            World.config(name, expose=expose, share=share, consume=consume)
            fake.put(name, {"/home/developer": f"agent-{name}-workspace",
                            **({SHARED_OUT: f"agent-{name}-shared"} if expose else {}),
                            **({PUBLIC: f"agent-{name}-public"} if share else {}), **(mounts or {})})

        @staticmethod
        def config(name, *, expose=False, share=False, consume=None):
            (exposing.add if expose else exposing.discard)(name)
            (public.add if share else public.discard)(name)
            if consume is not None:
                consuming[name] = consume

        @staticmethod
        def rename(old, new):
            assert db.rename_agent(old, new) is True
            fake.containers[new] = fake.containers.pop(old)
            fake.containers[new].name = f"agent-{new}"
            World.config(new, expose=old in exposing, share=old in public, consume=consuming.pop(old, None))
            exposing.discard(old), public.discard(old)
            for sources in consuming.values():
                sources[:] = [new if s == old else s for s in sources]

        @staticmethod
        def rebuild(name):
            asyncio.run(lc.recreate_container_with_updated_config(
                name, fake.containers[name], "owner", require_running=False))

        @staticmethod
        def rebuild_from_nothing(name):
            fake.containers.pop(name, None)
            asyncio.run(lc._provision_folders_and_run_agent_container(
                name, image="i", env_vars={}, labels={}, base_volumes={}, ssh_port=2222,
                cpu="2", memory="4g", full_capabilities=False))

    return World


# --------------------------------------------------------------------------- #
# The reported case
# --------------------------------------------------------------------------- #
def test_a_renamed_agent_keeps_its_shared_and_public_files(world):
    world.agent("a", expose=True, share=True)
    world.docker.files("a", SHARED_OUT).add("report.csv")
    world.docker.files("a", PUBLIC).add("page.html")
    world.rename("a", "b")
    world.rebuild("b")
    assert world.docker.files("b", SHARED_OUT) == {"report.csv"}
    assert world.docker.files("b", PUBLIC) == {"page.html"}
    assert set(world.docker.volumes) == {"agent-a-workspace", "agent-a-shared", "agent-a-public"}


def test_an_agent_reading_the_folder_keeps_seeing_it(world):
    world.agent("a", expose=True)
    world.docker.files("a", SHARED_OUT).add("report.csv")
    world.agent("reader", consume=["a"])
    world.rename("a", "b")
    world.rebuild("b")
    world.rebuild("reader")
    assert world.docker.files("reader", "/home/developer/shared-in/b") == {"report.csv"}
    # And the start check agrees, or the reader would be rebuilt on every start.
    assert world.check("reader") is True


def test_the_reader_finds_it_before_the_renamed_agent_was_restarted(world):
    world.agent("a", expose=True)
    world.docker.files("a", SHARED_OUT).add("report.csv")
    world.agent("reader", consume=["a"])
    world.rename("a", "b")
    assert world.check("reader") is False
    world.rebuild("reader")
    assert world.docker.files("reader", "/home/developer/shared-in/b") == {"report.csv"}


def test_a_rebuild_with_no_container_left_finds_them_too(world):
    """Deleted and recovered, or removed by hand."""
    world.agent("a", expose=True, share=True)
    world.docker.files("a", PUBLIC).add("page.html")
    world.rename("a", "b")
    world.rebuild_from_nothing("b")
    assert world.docker.files("b", PUBLIC) == {"page.html"}


# --------------------------------------------------------------------------- #
# Agents the bug already reached
# --------------------------------------------------------------------------- #
def _already_hit(world):
    """Renamed a -> b before the fix: b has been writing to a volume of its own."""
    world.agent("a", share=True)
    world.docker.files("a", PUBLIC).add("old.html")
    world.rename("a", "b")
    world.docker.put("b", {"/home/developer": "agent-a-workspace", PUBLIC: "agent-b-public"})
    world.docker.files("b", PUBLIC).add("new.html")


@pytest.mark.parametrize("how", ["rebuild", "rebuild_from_nothing"])
def test_an_agent_that_moved_on_keeps_its_newer_files(world, caplog, how):
    _already_hit(world)
    with caplog.at_level(logging.WARNING):
        getattr(world, how)("b")
    assert world.docker.files("b", PUBLIC) == {"new.html"}
    # The older files are named, so a person can bring them back.
    assert "agent-a-public" in caplog.text and "agent-b-public" in caplog.text


def test_a_second_rename_does_not_bring_the_stale_files_back(world):
    """By name alone the answer would be `agent-a-public`: the older files."""
    _already_hit(world)
    world.rename("b", "c")
    world.rebuild("c")
    assert world.docker.source("c", PUBLIC) == "agent-b-public"
    assert world.docker.files("c", PUBLIC) == {"new.html"}


def test_renaming_it_back_does_not_either(world):
    """a -> b -> a: the pinned name is the current one again."""
    _already_hit(world)
    world.rename("b", "a")
    world.rebuild("a")
    assert world.docker.files("a", PUBLIC) == {"new.html"}


# --------------------------------------------------------------------------- #
# A folder switched on after the rename
# --------------------------------------------------------------------------- #
def test_a_folder_enabled_after_a_rename_survives_the_next_one(world):
    world.agent("a")
    world.rename("a", "b")
    world.config("b", share=True)
    world.rebuild("b")
    world.docker.files("b", PUBLIC).add("page.html")
    created = world.docker.source("b", PUBLIC)
    # The purge reclaims a volume only when its label matches its name (#1581).
    assert created == "agent-a-public"
    assert world.docker.volumes[created]["labels"]["trinity.agent-name"] == "a"
    world.rename("b", "c")
    world.rebuild("c")
    assert world.docker.files("c", PUBLIC) == {"page.html"}


def test_a_folder_switched_off_is_not_mounted(world):
    world.agent("a", expose=True, share=True)
    world.rename("a", "b")
    world.config("b")
    world.rebuild("b")
    assert world.docker.source("b", SHARED_OUT) is None and world.docker.source("b", PUBLIC) is None


# --------------------------------------------------------------------------- #
# Everyone else
# --------------------------------------------------------------------------- #
def test_an_agent_that_was_never_renamed_is_unchanged(world, monkeypatch):
    from services.agent_service import folder_volumes
    world.agent("a", expose=True, share=True)
    monkeypatch.setattr(folder_volumes, "_container_mounts", MagicMock(side_effect=AssertionError))
    world.docker.inspected.clear()
    world.rebuild("a")
    assert world.docker.source("a", SHARED_OUT) == "agent-a-shared"
    # The same two inspects as before: no extra Docker call for the whole fleet.
    assert sorted(world.docker.inspected) == ["agent-a-public", "agent-a-shared"]


def test_a_mount_that_is_not_an_agent_folder_volume_is_not_followed(world):
    world.agent("a", share=True)
    world.rename("a", "b")
    world.docker.put("b", {PUBLIC: "someone-elses-data"})
    world.rebuild("b")
    assert world.docker.source("b", PUBLIC) == "agent-a-public"


def test_an_unreadable_docker_does_not_look_like_drift(world):
    """A reader whose mount cannot be checked keeps it (#2196)."""
    world.agent("a", expose=True)
    world.rename("a", "b")
    world.agent("reader", consume=["b"], mounts={"/home/developer/shared-in/b": "agent-a-shared"})
    world.docker.containers.pop("b")
    world.docker.down = True
    assert world.check("reader") is True


def test_the_folder_page_shows_the_real_volume_and_never_fails(world, monkeypatch):
    from services.agent_service import folder_volumes, folders
    monkeypatch.setattr(folders, "db", __import__("services.agent_service.lifecycle", fromlist=["db"]).db)
    world.agent("a", expose=True)
    world.rename("a", "b")
    assert asyncio.run(folders._shared_volume("b")) == "agent-a-shared"
    monkeypatch.setattr(folder_volumes, "folder_volume", AsyncMock(side_effect=RuntimeError("docker")))
    assert asyncio.run(folders._shared_volume("b")) == "agent-b-shared"


# --------------------------------------------------------------------------- #
# The owner is told where the older files are
# --------------------------------------------------------------------------- #
def _renamed_in_the_trail(old, new, at="2026-06-01T00:00:00Z"):
    """The audit row `rename_agent_now` writes."""
    import json
    import uuid
    from database import db
    db.create_audit_entry({"event_id": str(uuid.uuid4()), "event_type": "agent_lifecycle",
                           "event_action": "rename", "actor_type": "user", "timestamp": at, "source": "api",
                           "target_type": "agent", "target_id": new,
                           "details": json.dumps({"old_name": old, "new_name": new})})


def _left(agent, kind="public"):
    from database import db
    from services.agent_service import folder_volumes
    return asyncio.run(folder_volumes.left_behind(agent, kind, db_ops=db))


def test_the_volume_with_the_older_files_is_named(world):
    _already_hit(world)
    assert _left("b") == ["agent-a-public"]


def test_an_agent_that_lost_nothing_is_told_nothing(world):
    world.agent("a", share=True)
    world.rename("a", "b")
    assert _left("b") == []
    world.agent("plain", share=True)
    assert _left("plain") == []
    assert "agent-plain-public" not in world.docker.inspected


def test_newer_files_left_under_a_middle_name_are_named(world):
    """a -> b before the fix, b -> c, then the folder switched off and on: the
    container mounts nothing, no volume has the current name, and the pinned
    one is used. The files written as `b` are in a volume no row names."""
    _already_hit(world)
    _renamed_in_the_trail("a", "b")
    world.rename("b", "c")
    _renamed_in_the_trail("b", "c", at="2026-07-01T00:00:00Z")
    world.docker.put("c", {"/home/developer": "agent-a-workspace"})
    world.rebuild("c")
    assert world.docker.source("c", PUBLIC) == "agent-a-public"
    assert _left("c") == ["agent-b-public"]


def test_a_middle_name_another_agent_took_is_not_named(world):
    _already_hit(world)
    _renamed_in_the_trail("a", "b")
    world.rename("b", "c")
    _renamed_in_the_trail("b", "c", at="2026-07-01T00:00:00Z")
    world.docker.put("c", {"/home/developer": "agent-a-workspace"})
    world.agent("b", share=True)
    assert _left("c") == []


def test_a_rename_of_an_earlier_agent_of_the_same_name_is_not_followed(world):
    """The trail is read from this agent's creation on."""
    _already_hit(world)
    _renamed_in_the_trail("x", "a", at="2025-01-01T00:00:00Z")
    world.docker.volumes["agent-x-public"] = {"labels": {}, "files": {"theirs.html"}}
    _renamed_in_the_trail("a", "b")
    assert _left("b") == ["agent-a-public"]


@pytest.mark.parametrize("manages, told", [(True, ["agent-a-public"]), (False, [])])
def test_the_sharing_page_tells_only_who_manages_the_agent(world, monkeypatch, manages, told):
    from database import db
    from services.agent_service import file_sharing
    _already_hit(world)
    page = MagicMock(wraps=db)
    page.can_user_access_agent.return_value = True
    page.can_user_share_agent.return_value = manages
    page.get_file_sharing_enabled.return_value = True
    page.get_public_mount_path.return_value = PUBLIC
    monkeypatch.setattr(file_sharing, "db", page)
    monkeypatch.setattr(file_sharing, "agent_may_reach", lambda *a, **k: True)
    monkeypatch.setattr(file_sharing, "get_agent_container", lambda n: world.docker.containers[n])
    out = asyncio.run(file_sharing.get_file_sharing_status_logic("b", SimpleNamespace(username="u")))
    assert out["older_volumes"] == told


def test_the_pages_show_no_notice_when_docker_cannot_be_read(world):
    from services.agent_service import folder_volumes
    _already_hit(world)
    manager = MagicMock(wraps=__import__("database").db)
    manager.can_user_share_agent.return_value = True
    assert asyncio.run(folder_volumes.left_behind_for(SimpleNamespace(username="u"), "b", "public", db_ops=manager)) == ["agent-a-public"]
    world.docker.down = True
    assert asyncio.run(folder_volumes.left_behind_for(SimpleNamespace(username="u"), "b", "public", db_ops=manager)) == []


def test_another_agent_renamed_into_a_middle_name_is_not_followed(world):
    """a -> b -> c, then another agent x -> b. The newest rename row for `b` is
    x's. Its old name is not one of c's, and its volume is x's own folder."""
    _already_hit(world)
    _renamed_in_the_trail("a", "b")
    world.rename("b", "c")
    _renamed_in_the_trail("b", "c", at="2026-07-01T00:00:00Z")
    world.docker.put("c", {"/home/developer": "agent-a-workspace", PUBLIC: "agent-a-public"})
    del world.docker.volumes["agent-b-public"]
    world.agent("x", share=True)
    world.rename("x", "b")
    _renamed_in_the_trail("x", "b", at="2026-08-01T00:00:00Z")
    assert _left("c") == []


def test_a_middle_name_another_agent_keeps_its_volumes_under_is_not_named(world):
    """a -> b -> c, then a new agent created as `b` and renamed away. Nobody is
    named `b`, and `agent-b-public` is that agent's folder."""
    world.agent("a", share=True)
    world.rename("a", "b")
    _renamed_in_the_trail("a", "b")
    world.rename("b", "c")
    _renamed_in_the_trail("b", "c", at="2026-07-01T00:00:00Z")
    world.agent("b", share=True)
    world.rename("b", "d")
    _renamed_in_the_trail("b", "d", at="2026-08-01T00:00:00Z")
    assert _left("c") == []


# --------------------------------------------------------------------------- #
# A free name whose folder volume is another agent's
# --------------------------------------------------------------------------- #
def _taken(agent, new_name):
    from database import db
    from services.agent_service import folder_volumes
    return asyncio.run(folder_volumes.folder_volume_of_another(agent, new_name, db_ops=db))


def test_a_name_whose_folder_volume_is_in_use_is_not_free_for_another_agent(world):
    """a -> b before the fix wrote to `agent-b-public`; b -> c keeps it. The
    name `b` is free, and an agent renamed into it would mount that folder."""
    _already_hit(world)
    world.rename("b", "c")
    world.rebuild("c")
    assert world.docker.source("c", PUBLIC) == "agent-b-public"
    world.agent("x")
    assert _taken("x", "b") == "agent-b-public"
    assert _taken("x", "free") is None


def test_an_agent_may_be_renamed_back_to_a_name_it_keeps_volumes_under(world):
    _already_hit(world)
    world.rename("b", "c")
    world.rebuild("c")
    assert _taken("c", "b") is None    # the volume its container mounts
    assert _taken("c", "a") is None    # the name its volumes are pinned to


@pytest.mark.parametrize("docker_down, status", [(False, 409), (True, 503)])
def test_the_rename_route_refuses_before_anything_is_touched(world, monkeypatch, docker_down, status):
    import routers.agent_rename as mod
    from fastapi import HTTPException
    _already_hit(world)
    world.rename("b", "c")
    world.rebuild("c")
    world.agent("x")
    world.docker.down = docker_down
    rename = AsyncMock()
    monkeypatch.setattr(mod, "rename_agent_now", rename)
    monkeypatch.setattr(mod, "get_agent_container", lambda n: None)
    from db_harness import seed_user
    seed_user(1, "owner")
    user = SimpleNamespace(agent_name=None, scope="user", username="owner", role="user",
                           id=1, mcp_scope=None, email=None)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(mod.rename_agent_endpoint("x", SimpleNamespace(new_name="b"), MagicMock(), user))
    assert exc.value.status_code == status
    rename.assert_not_awaited()


def test_a_later_rename_into_a_middle_name_is_not_followed(world):
    """a -> b -> c. Later an agent since purged was renamed z -> b: no row
    holds `z` any more, and its volume is not one of c's."""
    world.agent("a", share=True)
    world.rename("a", "b")
    _renamed_in_the_trail("a", "b")
    world.rename("b", "c")
    _renamed_in_the_trail("b", "c", at="2026-07-01T00:00:00Z")
    _renamed_in_the_trail("z", "b", at="2026-08-01T00:00:00Z")
    world.docker.volumes["agent-z-public"] = {"labels": {}, "files": {"theirs.html"}}
    assert _left("c") == []


def test_an_agent_key_outside_its_reach_is_not_told(world):
    """An agent's key carries its owner's name. The owner manages `b`; the key
    of another of the owner's agents does not."""
    from models import User
    from services.agent_service import folder_volumes
    _already_hit(world)
    manager = MagicMock(wraps=__import__("database").db)
    manager.can_user_share_agent.return_value = True
    def told(**who):
        user = User(id=1, username="owner", role="user", **who)
        return asyncio.run(folder_volumes.left_behind_for(user, "b", "public", db_ops=manager))
    assert told() == ["agent-a-public"]
    assert told(agent_name="other", mcp_scope="agent") == []
    assert told(agent_name="b", mcp_scope="agent") == ["agent-a-public"]
