"""A failed recreate keeps the agent's old container (#5067).

`recreate_container_with_updated_config` used to stop the old container,
REMOVE it, and only then create the replacement. When that create failed (a
host that ran out of disk answers `docker create` with a 500 "no space left on
device"), the except branch handled only the #1809 409 name race and re-raised,
so the agent was left with no container at all and nothing to roll back to.

The recreate now parks the old container under a side name
(`agent-<name>.recreate-prev-<id12>`) instead of removing it, creates the
replacement under the real name, and only then removes the parked container. A
failed create removes any half-created replacement, renames the old container
back and starts it again if it was running, then re-raises the original error.

Pinned here, all against the real function with Docker faked at the
`lifecycle` seam:
  * create failure (with and without a half-created container) restores the
    old container under its own name, in its original run state;
  * success removes the parked container, and the create ran while the real
    name was free;
  * the #1809 paths: 409 adopts the concurrent winner and discards the parked
    container; an old container already gone (NotFound) proceeds as before;
  * a rename that fails for another reason aborts BEFORE anything is created;
  * the listing readers never report a parked container as a second agent,
    while the #2215 port scan still counts its port.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import docker
import pytest

pytestmark = pytest.mark.unit

AGENT = "scribe"
OLD_ID = "0123456789abcdef" * 4
PARKED = f"agent-{AGENT}.recreate-prev-{OLD_ID[:12]}"


class _FakeContainer:
    def __init__(self, name, cid, status):
        self.name = name
        self.id = cid
        self.status = status
        self.labels = {"trinity.platform": "agent", "trinity.agent-name": AGENT,
                       "trinity.ssh-port": "2301"}
        self.attrs = {
            "Config": {
                "Env": [f"AGENT_NAME={AGENT}"],
                "Image": "trinity-agent-base:latest",
                "Labels": dict(self.labels),
            },
            "HostConfig": {},
            "Mounts": [],
        }


class _World:
    """Docker, reduced to what the recreate touches: containers by name."""

    def __init__(self, old_status="running"):
        self.old = _FakeContainer(f"agent-{AGENT}", OLD_ID, old_status)
        self.by_name = {self.old.name: self.old}
        self.calls = []
        self.rename_error = None
        self.rename_back_error = None

    async def stop(self, c, *a, **k):
        self.calls.append(("stop", c.name))
        c.status = "exited"

    async def start(self, c, *a, **k):
        self.calls.append(("start", c.name))
        c.status = "running"

    async def remove(self, c, force=False):
        self.calls.append(("remove", c.name, force))
        if self.by_name.get(c.name) is not c:
            raise docker.errors.NotFound("gone")
        del self.by_name[c.name]

    async def rename(self, c, new_name):
        self.calls.append(("rename", c.name, new_name))
        err = self.rename_error if new_name != f"agent-{AGENT}" else self.rename_back_error
        if err is not None:
            raise err
        if self.by_name.get(c.name) is not c:
            raise docker.errors.NotFound("gone")
        if new_name in self.by_name:
            raise _api_error(409, "Conflict")
        del self.by_name[c.name]
        c.name = new_name
        self.by_name[new_name] = c

    async def reload(self, c):
        self.calls.append(("reload", c.name))

    def get(self, name):
        return self.by_name.get(f"agent-{name}")


def _response(status):
    return SimpleNamespace(status_code=status, reason="", url="http+docker://localhost/containers")


def _api_error(status, msg):
    return docker.errors.APIError(msg, response=_response(status), explanation=msg)


def _drive(monkeypatch, world, provision, **kw):
    from services.agent_service import lifecycle as lc
    import services.agent_service.pull_mode as pm

    monkeypatch.setattr(lc, "container_stop", world.stop)
    monkeypatch.setattr(lc, "container_start", world.start)
    monkeypatch.setattr(lc, "container_remove", world.remove)
    monkeypatch.setattr(lc, "container_rename", world.rename, raising=False)
    monkeypatch.setattr(lc, "container_reload", world.reload)
    monkeypatch.setattr(lc, "get_agent_container", world.get)
    monkeypatch.setattr(lc, "reserve_port_for_recreate", lambda port: world.calls.append(("reserve", port)))
    monkeypatch.setattr(lc, "_provision_folders_and_run_agent_container", provision)
    monkeypatch.setattr(lc, "validate_base_image", lambda image: None)
    monkeypatch.setattr(lc, "get_agent_full_capabilities", lambda: False)
    monkeypatch.setattr(lc, "get_agent_default_resources", lambda: {"cpu": "2", "memory": "4g"})
    monkeypatch.setattr(lc, "_apply_git_env_from_db", lambda *a, **k: None)
    monkeypatch.setattr(pm, "pull_mode_env_vars", lambda agent: {})

    async def _img(_i):
        return SimpleNamespace(labels={})

    monkeypatch.setattr(lc, "image_get", _img)
    for name, val in (
        ("get_agent_subscription_id", None), ("get_use_platform_api_key", False),
        ("get_resource_limits", None), ("get_guardrails_config", None),
        ("get_public_mount_path", "/home/developer/public"),
    ):
        monkeypatch.setattr(lc.db, name, (lambda v: (lambda *a, **k: v))(val))

    return asyncio.run(lc.recreate_container_with_updated_config(AGENT, world.old, "owner", **kw))


def _provision_failing(world, error, half_create=False):
    seen = {}

    async def _p(name, **kw):
        seen["names_during_create"] = set(world.by_name)
        if half_create:
            half = _FakeContainer(f"agent-{name}", "f" * 64, "created")
            world.by_name[half.name] = half
            seen["half"] = half
        raise error

    return _p, seen


# ---------------------------------------------------------------------------
# The bug: a failed create must leave the old container in place
# ---------------------------------------------------------------------------

def test_disk_full_create_restores_the_old_container_and_reraises(monkeypatch):
    world = _World("running")
    err = _api_error(500, "no space left on device")
    provision, seen = _provision_failing(world, err)

    with pytest.raises(docker.errors.APIError) as raised:
        _drive(monkeypatch, world, provision)

    assert raised.value is err, "the ORIGINAL error reaches the caller"
    # The create ran with the real name free and the old container parked.
    assert seen["names_during_create"] == {PARKED}
    # Afterwards: exactly the old container, under its own name, running again.
    assert world.by_name == {f"agent-{AGENT}": world.old}
    assert world.old.status == "running"
    assert ("rename", PARKED, f"agent-{AGENT}") in world.calls


def test_a_half_created_replacement_is_removed_before_the_rename_back(monkeypatch):
    # containers.run is create + start: a failed START leaves a "created"
    # container holding the real name, which would block the rename back.
    world = _World("running")
    provision, seen = _provision_failing(world, _api_error(500, "no space left on device"), half_create=True)

    with pytest.raises(docker.errors.APIError):
        _drive(monkeypatch, world, provision)

    assert ("remove", f"agent-{AGENT}", True) in world.calls
    assert world.by_name == {f"agent-{AGENT}": world.old}
    assert world.old.status == "running"
    remove_at = world.calls.index(("remove", f"agent-{AGENT}", True))
    rename_back_at = world.calls.index(("rename", PARKED, f"agent-{AGENT}"))
    assert remove_at < rename_back_at


def test_a_non_docker_error_also_rolls_back(monkeypatch):
    world = _World("running")
    provision, _ = _provision_failing(world, RuntimeError("cannot assign requested address"))

    with pytest.raises(RuntimeError):
        _drive(monkeypatch, world, provision)

    assert world.by_name == {f"agent-{AGENT}": world.old}
    assert world.old.status == "running"


def test_a_stopped_agent_is_restored_stopped(monkeypatch):
    # #2092: preserve_run_state on a stopped agent — the rollback must not
    # start what was not running.
    world = _World("exited")
    provision, _ = _provision_failing(world, _api_error(500, "no space left on device"))

    with pytest.raises(docker.errors.APIError):
        _drive(monkeypatch, world, provision, require_running=False, preserve_run_state=True)

    assert world.by_name == {f"agent-{AGENT}": world.old}
    assert world.old.status == "exited"
    assert not [c for c in world.calls if c[0] == "start"]


def test_a_failed_rename_back_is_logged_with_the_parked_name(monkeypatch, caplog):
    world = _World("running")
    world.rename_back_error = _api_error(500, "daemon hiccup")
    err = _api_error(500, "no space left on device")
    provision, _ = _provision_failing(world, err)

    with caplog.at_level(logging.ERROR), pytest.raises(docker.errors.APIError) as raised:
        _drive(monkeypatch, world, provision)

    assert raised.value is err, "a rollback failure never masks the original error"
    assert PARKED in world.by_name, "the old container still exists, parked"
    assert any(PARKED in r.getMessage() and r.levelno >= logging.ERROR for r in caplog.records)


# ---------------------------------------------------------------------------
# Success and the #1809 race paths
# ---------------------------------------------------------------------------

def test_success_removes_the_parked_container(monkeypatch):
    world = _World("running")
    seen = {}

    async def _ok(name, **kw):
        seen["names_during_create"] = set(world.by_name)
        new = _FakeContainer(f"agent-{name}", "a" * 64, "running")
        world.by_name[new.name] = new
        return new

    result = _drive(monkeypatch, world, _ok)

    assert seen["names_during_create"] == {PARKED}
    assert result.id == "a" * 64
    assert set(world.by_name) == {f"agent-{AGENT}"} and world.by_name[f"agent-{AGENT}"] is result
    assert ("remove", PARKED, True) in world.calls
    # #2215: the port reservation is still re-asserted before the window opens.
    assert world.calls.index(("reserve", 2301)) < world.calls.index(("rename", f"agent-{AGENT}", PARKED))


def test_409_adopts_the_winner_and_discards_the_parked_container(monkeypatch):
    world = _World("running")
    winner = _FakeContainer(f"agent-{AGENT}", "b" * 64, "running")

    async def _race(name, **kw):
        world.by_name[winner.name] = winner
        raise _api_error(409, "Conflict. The container name is already in use")

    result = _drive(monkeypatch, world, _race)

    assert result is winner
    assert world.by_name == {f"agent-{AGENT}": winner}
    assert not [c for c in world.calls if c[0] == "rename" and c[2] == f"agent-{AGENT}"]


def test_old_container_already_gone_proceeds_as_before(monkeypatch):
    # #1809: a concurrent start removed the old container first.
    world = _World("running")
    del world.by_name[world.old.name]

    async def _ok(name, **kw):
        new = _FakeContainer(f"agent-{name}", "c" * 64, "running")
        world.by_name[new.name] = new
        return new

    result = _drive(monkeypatch, world, _ok)
    assert result.id == "c" * 64
    assert world.by_name == {f"agent-{AGENT}": result}


def test_rename_failure_aborts_before_creating_anything(monkeypatch):
    world = _World("running")
    world.rename_error = _api_error(500, "rename refused")
    created = []

    async def _never(name, **kw):
        created.append(name)

    with pytest.raises(docker.errors.APIError):
        _drive(monkeypatch, world, _never)

    assert created == []
    assert world.by_name == {f"agent-{AGENT}": world.old}
    assert world.old.status == "running", "the stopped old container is started again"


# ---------------------------------------------------------------------------
# Readers during the window
# ---------------------------------------------------------------------------

def test_parked_name_is_recognised_and_real_names_are_not():
    from services.docker_service import is_recreate_parked_container_name

    assert is_recreate_parked_container_name(PARKED)
    assert is_recreate_parked_container_name("/" + PARKED)  # sparse Names form
    for real in (f"agent-{AGENT}", "agent-recreate-prev", "agent-a.recreate-prev-xyz",
                 "agent-a-recreate-prev-0123456789ab", None, ""):
        assert not is_recreate_parked_container_name(real)


class _Listed:
    def __init__(self, name, status="exited"):
        self.name = name
        self.id = name
        self.status = status
        self.labels = {"trinity.platform": "agent", "trinity.ssh-port": "2301",
                       "trinity.agent-name": AGENT}
        self.attrs = {"Names": ["/" + name], "Labels": dict(self.labels),
                      "Config": {"Env": [], "Labels": dict(self.labels)}, "Mounts": []}


def _fake_client(containers):
    return SimpleNamespace(containers=SimpleNamespace(list=lambda **kw: list(containers)))


def test_listing_readers_skip_a_parked_container(monkeypatch):
    import services.docker_service as ds

    listed = [_Listed(f"agent-{AGENT}", "running"), _Listed(PARKED)]
    monkeypatch.setattr(ds, "docker_client", _fake_client(listed))

    assert [a.name for a in ds.list_all_agents_fast()] == [AGENT]
    assert [a.name for a in ds.list_all_agents()] == [AGENT]
    assert ds.agent_container_states() == {AGENT: "running"}
    assert set(ds.agent_container_runtimes()) == {AGENT}
    assert set(ds.agent_container_runtime_labels()) == {AGENT}


def test_workspace_volume_map_skips_a_parked_container(monkeypatch):
    import services.docker_utils as du

    def _with_mount(c):
        c.attrs["Mounts"] = [{"Type": "volume", "Destination": du.AGENT_HOME_PATH,
                              "Name": f"agent-{AGENT}-workspace"}]
        return c

    listed = [_with_mount(_Listed(f"agent-{AGENT}")), _with_mount(_Listed(PARKED))]
    monkeypatch.setattr(du, "docker_client", _fake_client(listed))

    assert asyncio.run(du.get_agent_workspace_volume_map()) == {AGENT: f"agent-{AGENT}-workspace"}


def test_port_scan_still_counts_a_parked_container(monkeypatch):
    # #2215: during the window the old container keeps its trinity.ssh-port
    # label, so the allocator keeps the port out of reach. Deliberately NOT
    # filtered.
    import services.docker_service as ds

    monkeypatch.setattr(ds, "docker_client", _fake_client([_Listed(PARKED)]))
    assert ds._existing_agent_ports_strict() == {2301}
