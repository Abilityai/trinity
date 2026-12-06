"""Update a deployed agent in place from a local archive.

`deploy-local` versions every redeploy (`scout` -> `scout-2`), so the new
name loses everything keyed by the old one: permissions, schedules, event
subscriptions, autonomy, credentials, shared folders. `update_local_agent_logic`
(POST /api/agents/{name}/update-local) instead replaces the template-managed
files of an agent the caller manages, keeps its name, volumes and every
platform record, and restarts it.

These tests drive the real logic with docker and the lifecycle stubbed at the
module seams, reusing the #2060 archive harness.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from services.agent_service import deploy as deploy_mod
from services.agent_service import update_local as upd
from unit.test_2060_deploy_integrity import _build_archive, templates_dir  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

AGENT = "scout-2"
TEMPLATE_YAML = "name: scout\ntype: business-assistant\nresources:\n  cpu: '2'\n  memory: 4g\n"
OLD_TEMPLATE = {
    "template.yaml": TEMPLATE_YAML,
    "CLAUDE.md": "# old\n",
    "skills/old.md": "old skill\n",
    ".mcp.json.template": "{}\n",
}


def _req(archive, credentials=None, require_manifest=False):
    return SimpleNamespace(archive=archive, credentials=credentials,
                           require_manifest=bool(require_manifest))


@pytest.fixture
def user():
    return SimpleNamespace(username="admin", email="admin@example.com", role="admin", id=1)


@pytest.fixture
def world(templates_dir, monkeypatch):
    """A running local agent `scout-2` (template `local:scout-2`) whose
    deploy-store copy holds OLD_TEMPLATE."""
    store = templates_dir / AGENT
    for rel, text in OLD_TEMPLATE.items():
        p = store / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    container = SimpleNamespace(
        name=f"agent-{AGENT}", status="running",
        labels={"trinity.template": f"local:{AGENT}"},
        attrs={"Config": {"Labels": {"trinity.template": f"local:{AGENT}"}}},
    )
    calls = SimpleNamespace(volume=[], stop=[], start=[], recreate=[], started=[])

    def apply(volume, staged, remove, skip):
        written = sorted(
            str(p.relative_to(staged)) for p in staged.rglob("*")
            if (p.is_file() or p.is_symlink())
            and Path(p.relative_to(staged)).parts[0] not in skip
        )
        calls.volume.append(dict(volume=volume, remove=sorted(remove), written=written,
                                 thread=threading.current_thread()))

    async def stop(c, **kw):
        calls.stop.append(c.name)
        c.status = "exited"

    async def start(c, **kw):
        calls.start.append(c.name)
        c.status = "running"

    async def recreate(name, old, owner, **kw):
        calls.recreate.append(dict(name=name, **kw))
        return container

    async def start_internal(name, **kw):
        calls.started.append(name)
        return {"message": "started"}

    monkeypatch.setattr(upd, "get_agent_container", lambda n: container if n == AGENT else None)
    monkeypatch.setattr(upd, "container_stop", stop)
    monkeypatch.setattr(upd, "container_start", start)
    monkeypatch.setattr(upd, "container_reload", AsyncMock())
    monkeypatch.setattr(upd, "_apply_to_workspace_volume", apply)
    monkeypatch.setattr(upd, "_workspace_volume_name", lambda n: f"agent-{n}-workspace")
    monkeypatch.setattr(upd, "recreate_container_with_updated_config", recreate)
    monkeypatch.setattr(upd, "start_agent_internal", start_internal)
    monkeypatch.setattr(upd.db, "is_system_agent", lambda n: False)
    monkeypatch.setattr(upd.db, "get_agent_ephemeral_info", lambda n: None)
    monkeypatch.setattr(upd.db, "get_agent_owner", lambda n: {"owner_username": "admin"})
    monkeypatch.setattr(deploy_mod, "_deploy_lock_client", lambda: None, raising=False)
    return SimpleNamespace(store=store, container=container, calls=calls, mp=monkeypatch)


NEW_FILES = {
    "template.yaml": TEMPLATE_YAML,
    "CLAUDE.md": "# new\n",
    "skills/new.md": "new skill\n",
    ".mcp.json.template": "{}\n",
}


async def _update(archive, user, **kw):
    return await upd.update_local_agent_logic(AGENT, _req(archive, **kw), user)


def _archive(files, **kw):
    # _build_archive always adds DEFAULT_FILES (template.yaml, CLAUDE.md); ours override them.
    return _build_archive(AGENT, files=files, **kw)


# --- the update itself -------------------------------------------------------

async def test_update_keeps_the_name_and_replaces_template_files(world, user):
    r = await _update(_archive(NEW_FILES), user)

    assert r.status == "success"
    assert r.agent_name == AGENT                    # no scout-3
    vol = world.calls.volume[0]
    assert vol["volume"] == f"agent-{AGENT}-workspace"   # the agent's own volume
    assert "skills/new.md" in vol["written"] and "CLAUDE.md" in vol["written"]
    assert vol["remove"] == ["skills/old.md"]        # dropped from the template
    # the deploy store now holds the new template, so local:<name> stays truthful
    assert (world.store / "CLAUDE.md").read_text() == "# new\n"
    assert not (world.store / "skills/old.md").exists()
    assert r.files_removed == ["skills/old.md"]
    assert r.restarted is True
    # no leftover staging directories beside the store
    assert sorted(p.name for p in world.store.parent.iterdir()) == [AGENT]


async def test_running_agent_is_stopped_written_recreated_and_started(world, user):
    await _update(_archive(NEW_FILES), user)
    c = world.calls
    assert c.stop == [f"agent-{AGENT}"]
    assert len(c.recreate) == 1
    rc = c.recreate[0]
    assert rc["require_running"] is False and rc["preserve_run_state"] is True
    assert c.started == [AGENT]     # the full start path: credentials, skills, read-only hooks


async def test_stopped_agent_is_updated_and_left_stopped(world, user):
    world.container.status = "exited"
    r = await _update(_archive(NEW_FILES), user)
    assert world.calls.stop == []
    assert len(world.calls.recreate) == 1
    assert world.calls.started == []
    assert r.restarted is False


async def test_agent_state_outside_the_template_is_never_removed(world, user):
    # logs/ and memory/ are not in the old template: the update must not list them.
    r = await _update(_archive(NEW_FILES), user)
    assert all(not p.startswith(("logs/", "memory/")) for p in world.calls.volume[0]["remove"])
    assert r.files_removed == ["skills/old.md"]


async def test_credential_files_in_the_archive_are_not_applied(world, user):
    files = dict(NEW_FILES, **{".env": "TOKEN=x\n", ".mcp.json": "{}\n"})
    (world.store / ".env").write_text("OLD=1\n")
    r = await _update(_archive(files), user)
    vol = world.calls.volume[0]
    assert ".env" not in vol["written"] and ".mcp.json" not in vol["written"]
    assert ".env" not in vol["remove"]
    assert any(".env" in w and "kept" in w for w in r.warnings)


async def test_request_credentials_are_refused(world, user):
    with pytest.raises(HTTPException) as e:
        await _update(_archive(NEW_FILES), user, credentials={"A": "b"})
    assert e.value.status_code == 400
    assert e.value.detail["code"] == "CREDENTIALS_NOT_ACCEPTED"
    assert world.calls.stop == []


async def test_system_agent_is_refused(world, user):
    world.mp.setattr(upd.db, "is_system_agent", lambda n: True)
    with pytest.raises(HTTPException) as e:
        await _update(_archive(NEW_FILES), user)
    assert e.value.status_code == 403
    assert world.calls.stop == []


async def test_agent_not_deployed_from_a_local_archive_is_refused(world, user):
    world.container.labels["trinity.template"] = "github:org/repo"
    world.container.attrs["Config"]["Labels"]["trinity.template"] = "github:org/repo"
    with pytest.raises(HTTPException) as e:
        await _update(_archive(NEW_FILES), user)
    assert e.value.status_code == 409
    assert e.value.detail["code"] == "NOT_A_LOCAL_AGENT"
    assert world.calls.stop == []


async def test_manifest_drift_is_refused_before_any_side_effect(world, user):
    archive = _archive(NEW_FILES, manifest_extra=[{"path": "missing.md", "sha256": "0" * 64}])
    with pytest.raises(HTTPException) as e:
        await _update(archive, user)
    assert e.value.detail["code"] == "MANIFEST_DRIFT"
    assert world.calls.stop == [] and world.calls.volume == []
    assert (world.store / "CLAUDE.md").read_text() == "# old\n"


async def test_volume_write_runs_off_the_event_loop(world, user):
    """The volume write spools a tar, may pull an image and waits on a helper container:
    it must not block the backend's event loop (heartbeats, websockets, other requests)."""
    await _update(_archive(NEW_FILES), user)
    assert world.calls.volume, "the volume was not written"
    assert world.calls.volume[0]["thread"] is not threading.main_thread()


async def test_failed_volume_write_restarts_the_agent_and_keeps_the_store(world, user):
    def boom(*a, **kw):
        raise RuntimeError("docker went away")
    world.mp.setattr(upd, "_apply_to_workspace_volume", boom)
    with pytest.raises(HTTPException) as e:
        await _update(_archive(NEW_FILES), user)
    assert e.value.status_code == 500
    assert world.calls.start == [f"agent-{AGENT}"]       # put back the way it was
    assert (world.store / "CLAUDE.md").read_text() == "# old\n"
    assert sorted(p.name for p in world.store.parent.iterdir()) == [AGENT]


async def test_template_name_need_not_match_the_agent_name(world, user):
    # template.yaml says "scout"; the agent is scout-2. The path names the target.
    r = await _update(_archive(NEW_FILES), user)
    assert r.agent_name == AGENT

