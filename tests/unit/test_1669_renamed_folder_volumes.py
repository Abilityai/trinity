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
