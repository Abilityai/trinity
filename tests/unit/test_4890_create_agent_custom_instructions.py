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


def _boot(home: Path, config_dir: Path) -> str:
    if shutil.which("bash") is None:  # pragma: no cover
        pytest.skip("bash not available")
    block = _BLOCK.search(_STARTUP.read_text(encoding="utf-8"))
    assert block, "custom-instructions markers missing from startup.sh"
    script = (
        block.group(1)
        .replace("/home/developer", str(home))
        .replace("/config/", f"{config_dir}/")
    )
    proc = subprocess.run(
        ["bash", "-c", script], env=dict(os.environ), capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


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


def test_the_dead_configure_agent_call_is_gone():
    """The script it ran never existed; the line is what made the drop silent.
    Pinned on top of the executed tests above."""
    assert "configure_agent.py" not in _STARTUP.read_text(encoding="utf-8")
