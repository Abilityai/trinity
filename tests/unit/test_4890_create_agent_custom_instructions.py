"""Instructions given at creation reach the agent's CLAUDE.md, or the call is refused (#4890).

`create_agent` accepted `custom_instructions`, wrote them into
`/config/agent-config.yaml`, and `startup.sh` handed that file to
`/app/configure_agent.py` — a script that has never existed in the image. The
call answered success and the agent booted with no CLAUDE.md.

Now the backend stages the text as its own file, mounts it read-only at
`/config/custom-instructions.md`, and `startup.sh` writes it into
`~/CLAUDE.md` once (a marker on the workspace volume keeps a restart from
writing it twice). A `github:` agent that stays git-synced is refused with a
named 422 instead: its CLAUDE.md belongs to the repository, and writing into a
tracked file would be pushed upstream or conflict with the next pull.

The backend tests run the real staging, mount and create entry point; the
startup tests run the real block out of `startup.sh` in bash with
`/home/developer` and `/config` pointed at temp dirs.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_BACKEND_STR = str(Path(__file__).resolve().parents[2] / "src" / "backend")
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)

pytestmark = pytest.mark.unit

AGENT = "agent-a"
TEXT = (
    "You are the copywriter of a small design shop. Keep every answer under 60 words. "
    "When asked for the house style, answer exactly: HOUSE-STYLE-42."
)
MOUNT = "/config/custom-instructions.md"


def _crud():
    pytest.importorskip("docker", reason="backend venv required (crud imports docker)")
    from services.agent_service import crud

    return crud


def _user():
    from models import User

    return User(id=1, username="owner", role="creator")


def _config(**kw):
    from models import AgentConfig

    return AgentConfig(name=AGENT, **kw)


def _mounts(crud, monkeypatch, tmp_path, config) -> dict:
    """Run the real staging + mount assembly with the staging root in tmp."""
    monkeypatch.setattr(crud, "_STAGING_ROOT", str(tmp_path))

    async def _noop(*a, **k):
        return None

    for name in ("_workspace_volume_mount", "_shared_folder_mounts", "_public_volume_mount"):
        monkeypatch.setattr(crud, name, _noop)
    config_path, credentials_path, template_volume, cred_files_volume = crud._stage_config_files(
        config, {}, None
    )
    return asyncio.run(crud._build_volume_mounts(
        config, config_path, credentials_path, template_volume, cred_files_volume, None,
    ))


def _instruction_mount(volumes: dict):
    return [(src, spec) for src, spec in volumes.items() if spec["bind"] == MOUNT]


# ---------------------------------------------------------------------------
# Backend: staging and the mount
# ---------------------------------------------------------------------------

def test_instructions_are_mounted_into_the_container(monkeypatch, tmp_path):
    crud = _crud()
    volumes = _mounts(crud, monkeypatch, tmp_path, _config(custom_instructions=TEXT))

    found = _instruction_mount(volumes)
    assert len(found) == 1, volumes
    src, spec = found[0]
    assert spec["mode"] == "ro"
    assert Path(src).read_text(encoding="utf-8").strip() == TEXT


def test_no_instructions_means_no_mount(monkeypatch, tmp_path):
    crud = _crud()
    volumes = _mounts(crud, monkeypatch, tmp_path, _config())
    assert _instruction_mount(volumes) == []


def test_blank_instructions_mean_no_mount(monkeypatch, tmp_path):
    crud = _crud()
    config = _config(custom_instructions="   \n\t ")
    crud._check_custom_instructions(config)
    assert config.custom_instructions is None
    assert _instruction_mount(_mounts(crud, monkeypatch, tmp_path, config)) == []


def test_a_stale_staged_file_from_an_earlier_agent_is_not_mounted(monkeypatch, tmp_path):
    """Same name, recreated without instructions: the old text must not come back."""
    crud = _crud()
    (tmp_path / f"agent-{AGENT}-instructions.md").write_text("OLD AGENT TEXT")
    assert _instruction_mount(_mounts(crud, monkeypatch, tmp_path, _config())) == []


# ---------------------------------------------------------------------------
# Backend: the refusal, through the real create entry point
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("intent", [None, "clone", "fork"])
def test_a_git_synced_github_agent_with_instructions_is_refused(intent):
    from fastapi import HTTPException

    crud = _crud()
    config = _config(template="github:owner/repo", custom_instructions=TEXT, import_intent=intent)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(crud.create_agent_internal(config, _user()))
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "CUSTOM_INSTRUCTIONS_NOT_APPLICABLE"
    assert "CLAUDE.md" in exc.value.detail["error"]


@pytest.mark.parametrize("kw", [
    {"template": "github:owner/repo", "import_intent": "copy", "custom_instructions": TEXT},
    {"template": "local:scout", "custom_instructions": TEXT},
    {"custom_instructions": TEXT},
    {"template": "github:owner/repo"},
])
def test_other_creations_pass_the_check(kw):
    crud = _crud()
    crud._check_custom_instructions(_config(**kw))  # does not raise


# ---------------------------------------------------------------------------
# Agent: the startup.sh block
# ---------------------------------------------------------------------------

_STARTUP = Path(__file__).resolve().parents[2] / "docker" / "base-image" / "startup.sh"
_BLOCK = re.compile(r"# >>> custom-instructions\n(.*?)# <<< custom-instructions", re.S)


def _boot(home: Path, config_dir: Path) -> subprocess.CompletedProcess:
    """Run the real block. The container's writable layer (`/var/lib/trinity`)
    is the `layer` dir beside `home`: a recreate is a fresh, empty one."""
    if shutil.which("bash") is None:  # pragma: no cover
        pytest.skip("bash not available")
    block = _BLOCK.search(_STARTUP.read_text(encoding="utf-8"))
    assert block, "custom-instructions markers missing from startup.sh"
    layer = home.parent / "layer"
    layer.mkdir(exist_ok=True)
    script = (
        block.group(1)
        .replace("/home/developer", str(home))
        .replace("/config/", f"{config_dir}/")
        .replace("/var/lib/trinity", str(layer))
    )
    proc = subprocess.run(
        ["bash", "-c", script], env=dict(os.environ), capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    return proc


def _dirs(tmp_path: Path, text: str | None = TEXT) -> tuple[Path, Path]:
    home, cfg = tmp_path / "home", tmp_path / "config"
    home.mkdir()
    cfg.mkdir()
    if text is not None:
        (cfg / "custom-instructions.md").write_text(text + "\n")
    return home, cfg


def test_an_agent_with_no_template_gets_a_claude_md_carrying_the_instructions(tmp_path):
    home, cfg = _dirs(tmp_path)
    _boot(home, cfg)
    assert TEXT in (home / "CLAUDE.md").read_text()


def test_a_template_claude_md_keeps_its_content_and_gains_the_instructions(tmp_path):
    home, cfg = _dirs(tmp_path)
    (home / "CLAUDE.md").write_text("# Scout\n\nTemplate identity.\n")
    _boot(home, cfg)
    body = (home / "CLAUDE.md").read_text()
    assert body.startswith("# Scout\n\nTemplate identity.\n")
    assert TEXT in body


def test_a_restart_does_not_write_them_twice(tmp_path):
    home, cfg = _dirs(tmp_path)
    _boot(home, cfg)
    _boot(home, cfg)
    assert (home / "CLAUDE.md").read_text().count(TEXT) == 1


def test_the_agent_may_edit_its_claude_md_afterwards(tmp_path):
    """Applied once: a later boot of the same container never puts them back."""
    home, cfg = _dirs(tmp_path)
    _boot(home, cfg)
    (home / "CLAUDE.md").write_text("# Rewritten by the owner\n")
    _boot(home, cfg)
    assert (home / "CLAUDE.md").read_text() == "# Rewritten by the owner\n"


def test_no_mounted_file_leaves_the_workspace_alone(tmp_path):
    home, cfg = _dirs(tmp_path, text=None)
    _boot(home, cfg)
    assert not (home / "CLAUDE.md").exists()


def test_a_symlinked_claude_md_is_refused_and_nothing_is_written_through_it(tmp_path):
    """Validation nEAgVJ09: a template's dangling CLAUDE.md link aimed the write
    at .trinity/setup.sh, which startup.sh then runs in the same boot."""
    home, cfg = _dirs(tmp_path)
    (home / ".trinity").mkdir()
    target = home / ".trinity" / "setup.sh"
    (home / "CLAUDE.md").symlink_to(target)

    proc = _boot(home, cfg)

    assert not target.exists(), "the instructions were written through the link"
    assert (home / "CLAUDE.md").is_symlink()
    assert "symlink" in proc.stderr
    assert not (home / ".trinity" / "custom-instructions-applied").exists()


def test_a_symlink_to_an_existing_file_leaves_that_file_untouched(tmp_path):
    home, cfg = _dirs(tmp_path)
    (home / ".ssh").mkdir()
    keys = home / ".ssh" / "authorized_keys"
    keys.write_text("ssh-ed25519 AAAA owner\n")
    (home / "CLAUDE.md").symlink_to(keys)

    _boot(home, cfg)

    assert keys.read_text() == "ssh-ed25519 AAAA owner\n"


def test_a_lost_volume_marker_does_not_write_them_again_on_a_restart(tmp_path):
    """The agent deletes ~/.trinity (or a force-replace pull drops it): the
    writable-layer marker still holds, so an edit made since is kept."""
    home, cfg = _dirs(tmp_path)
    _boot(home, cfg)
    (home / "CLAUDE.md").write_text("# Rewritten by the owner\n")
    shutil.rmtree(home / ".trinity")

    _boot(home, cfg)

    assert (home / "CLAUDE.md").read_text() == "# Rewritten by the owner\n"


def test_the_volume_marker_alone_holds_across_a_fresh_writable_layer(tmp_path):
    """A recreate wipes the writable layer; the volume marker still holds."""
    home, cfg = _dirs(tmp_path)
    _boot(home, cfg)
    (home / "CLAUDE.md").write_text("# Edited\n")
    shutil.rmtree(tmp_path / "layer")

    _boot(home, cfg)

    assert (home / "CLAUDE.md").read_text() == "# Edited\n"


# ---------------------------------------------------------------------------
# Backend: a recreate does not carry the staged file forward
# ---------------------------------------------------------------------------

def test_a_recreate_drops_the_instructions_mount_and_keeps_the_others(monkeypatch):
    """A recreate copies the old container's bind mounts. Carried forward, the
    staged file would be offered to every later container, held back only by
    a marker on the agent's own volume."""
    pytest.importorskip("docker", reason="backend venv required")
    from types import SimpleNamespace

    from services.agent_service import lifecycle

    captured = {}

    async def _fake_provision(agent_name, **kw):
        captured.update(kw)
        return SimpleNamespace(name=f"agent-{agent_name}")

    old = SimpleNamespace(
        attrs={
            "Config": {"Env": ["AGENT_NAME=scout"], "Image": "trinity-agent-base:latest",
                       "Labels": {"trinity.ssh-port": "2222"}},
            "HostConfig": {"RestartPolicy": {}},
            "Mounts": [
                {"Type": "bind", "Source": "/tmp/agent-scout.yaml",
                 "Destination": "/config/agent-config.yaml", "RW": False},
                {"Type": "bind", "Source": "/tmp/agent-scout-instructions.md",
                 "Destination": MOUNT, "RW": False},
            ],
        },
        status="running",
    )

    monkeypatch.setattr(lifecycle, "_provision_folders_and_run_agent_container", _fake_provision)
    monkeypatch.setattr(lifecycle, "validate_base_image", lambda image: None)
    monkeypatch.setattr(lifecycle, "get_agent_full_capabilities", lambda: False)
    monkeypatch.setattr(lifecycle, "get_agent_default_resources", lambda: {"cpu": "2", "memory": "4g"})

    async def _noop(*a, **kw):
        return None
    monkeypatch.setattr(lifecycle, "container_stop", _noop)
    monkeypatch.setattr(lifecycle, "container_remove", _noop)

    async def _img(_i):
        return SimpleNamespace(labels={})
    monkeypatch.setattr(lifecycle, "image_get", _img)

    for name, val in (
        ("get_agent_subscription_id", None), ("get_resource_limits", None),
        ("get_guardrails_config", None), ("get_agent_github_pat", None),
        ("get_git_config", None), ("get_public_mount_path", "/home/developer/public"),
    ):
        monkeypatch.setattr(lifecycle.db, name, (lambda v: (lambda *a, **k: v))(val))

    asyncio.run(lifecycle.recreate_container_with_updated_config("scout", old, "system"))

    binds = {spec["bind"] for spec in captured["base_volumes"].values()}
    assert MOUNT not in binds
    assert "/config/agent-config.yaml" in binds


# ---------------------------------------------------------------------------
# Router: who may set instructions at creation
# ---------------------------------------------------------------------------

HOLDER = "fleet-orchestrator"


def _key(agent=HOLDER):
    from types import SimpleNamespace

    return SimpleNamespace(id=1, username="owner", email="o@example.com", role="admin",
                           mcp_scope="agent", agent_name=agent, connector_agent=None,
                           mcp_key_id="key-1")


def _request():
    from types import SimpleNamespace

    return SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), method="POST",
                           scope={"path": "/api/agents"}, state=SimpleNamespace(request_id="r1"),
                           path_params={})


@pytest.fixture
def grants(monkeypatch):
    """Capabilities answered from a map the test owns; no turn is restricted."""
    pytest.importorskip("docker", reason="backend venv required")
    from unittest.mock import AsyncMock
    import importlib

    from database import db
    from services import turn_tier_service

    held = {HOLDER: {"agents.manage", "instructions.manage"}}
    monkeypatch.setattr(db, "agent_has_capability", lambda agent, cap: cap in held.get(agent, set()))
    monkeypatch.setattr(db, "get_agent_owner", lambda agent: {"owner_username": "owner"})
    monkeypatch.setattr(turn_tier_service, "acting_turn", lambda db_, principal: None)
    monkeypatch.setattr(turn_tier_service, "running_turn_restricts", lambda db_, agent: False)
    monkeypatch.setattr(turn_tier_service, "running_share_people", lambda db_, agent: set())
    audit = importlib.import_module("services.platform_audit_service")
    monkeypatch.setattr(audit.platform_audit_service, "log", AsyncMock(return_value="evt"))
    return held


def _gate():
    from routers import agents as agents_router

    return agents_router.create_agent_endpoint.__globals__["_require_create_capability"]


def test_a_durable_create_with_instructions_needs_instructions_manage(grants):
    from fastapi import HTTPException

    grants[HOLDER].discard("instructions.manage")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_gate()(_request(), _key(), _config(custom_instructions=TEXT)))
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "instruction_management_not_permitted"


def test_the_same_key_creates_without_instructions(grants):
    grants[HOLDER].discard("instructions.manage")
    asyncio.run(_gate()(_request(), _key(), _config()))
    asyncio.run(_gate()(_request(), _key(), _config(custom_instructions="  \n ")))


def test_a_holder_of_both_grants_may_set_instructions(grants):
    asyncio.run(_gate()(_request(), _key(), _config(custom_instructions=TEXT)))


def test_a_person_is_not_asked_for_the_grant(grants):
    from types import SimpleNamespace

    person = SimpleNamespace(id=1, username="owner", email="o@example.com", role="creator",
                             mcp_scope=None, agent_name=None, connector_agent=None,
                             mcp_key_id=None)
    asyncio.run(_gate()(_request(), person, _config(custom_instructions=TEXT)))


def test_a_key_in_a_shared_persons_turn_cannot_set_instructions(grants, monkeypatch):
    """The Files API drops this key to the share tier, which cannot write
    CLAUDE.md; create_agent must not be the way round it, grants or not."""
    from fastapi import HTTPException

    from services import turn_tier_service

    monkeypatch.setattr(turn_tier_service, "running_turn_restricts", lambda db_, agent: True)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_gate()(_request(), _key(), _config(custom_instructions=TEXT)))
    assert exc.value.status_code == 403


def test_the_route_fence_refuses_any_create_in_a_shared_persons_turn():
    """The first layer, in `get_current_user`: POST /api/agents is owner tier
    in a restricted turn, with or without instructions."""
    pytest.importorskip("docker", reason="backend venv required")
    from services import route_tier_service

    assert route_tier_service.refused_in_restricted_turn("POST", _request()) == "owner_tier"


# ---------------------------------------------------------------------------
# The refusal text
# ---------------------------------------------------------------------------

def test_the_refusal_says_a_copy_is_cut_off_from_the_repository():
    from fastapi import HTTPException

    crud = _crud()
    with pytest.raises(HTTPException) as exc:
        crud._check_custom_instructions(_config(template="github:owner/repo", custom_instructions=TEXT))
    text = exc.value.detail["error"]
    assert "import_intent='copy'" in text
    assert "never pulls from it again" in text


def test_the_refusal_does_not_offer_copy_to_an_ephemeral_agent():
    """copy + ephemeral is itself refused, so offering it leads to a second 422."""
    from fastapi import HTTPException

    crud = _crud()
    with pytest.raises(HTTPException) as exc:
        crud._check_custom_instructions(_config(
            template="github:owner/repo", custom_instructions=TEXT, ephemeral={"ttl_seconds": 600},
        ))
    assert exc.value.detail["code"] == "CUSTOM_INSTRUCTIONS_NOT_APPLICABLE"
    assert "copy" not in exc.value.detail["error"]


def test_the_dead_configure_agent_call_is_gone():
    """The script it ran never existed; the line is what made the drop silent.
    Pinned on top of the executed tests above."""
    assert "configure_agent.py" not in _STARTUP.read_text(encoding="utf-8")
