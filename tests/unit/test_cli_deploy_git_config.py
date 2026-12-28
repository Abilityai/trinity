"""`trinity deploy` lists files the same way whatever the directory's git config says."""

import io
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

pytest.importorskip("click")
pytest.importorskip("yaml")
pytest.importorskip("httpx")

CLI = Path(__file__).resolve().parents[2] / "src" / "cli"
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

from trinity_cli.commands.deploy import _create_archive  # noqa: E402

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("git") is None, reason="needs git"),
]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.mark.parametrize("separate_git_dir", [False, True], ids=["git-dir", "git-file"])
def test_packaging_ignores_the_directory_git_config(tmp_path, separate_git_dir):
    agent = tmp_path / "agent"
    agent.mkdir()
    if separate_git_dir:
        _git(agent, "init", "-q", "--separate-git-dir", str(tmp_path / "gitdir"))
        assert (agent / ".git").is_file()
    else:
        _git(agent, "init", "-q")
    (agent / "template.yaml").write_text("name: a\n")
    (agent / ".gitignore").write_text("ignored.txt\n")
    (agent / "ignored.txt").write_text("x\n")

    marker = tmp_path / "marker"
    helper = tmp_path / "helper.sh"
    helper.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    helper.chmod(0o755)
    _git(agent, "config", "core.fsmonitor", str(helper))

    # Control: without the overrides this configuration does take effect.
    _git(agent, "ls-files", "--others")
    assert marker.exists()
    marker.unlink()

    data = _create_archive(agent)

    assert not marker.exists()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        names = set(tar.getnames())
    assert {"template.yaml", ".gitignore"} <= names
    # .gitignore honoured: the git listing was used, not the directory walk.
    assert "ignored.txt" not in names


def test_packaging_does_not_contact_a_remote(tmp_path):
    """A partial clone with an absent object is listed without fetching it."""
    agent = tmp_path / "agent"
    (agent / "sub").mkdir(parents=True)
    _git(agent, "init", "-q")
    (agent / "template.yaml").write_text("name: a\n")
    (agent / "sub" / ".gitignore").write_text("ignored.txt\n")
    _git(agent, "add", "-A")
    blob = subprocess.run(
        ["git", "rev-parse", ":sub/.gitignore"],
        cwd=agent, check=True, capture_output=True, text=True,
    ).stdout.strip()
    _git(agent, "update-index", "--skip-worktree", "sub/.gitignore")
    (agent / "sub" / ".gitignore").unlink()
    (agent / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    (agent / "sub" / "new.txt").write_text("x\n")

    marker = tmp_path / "marker"
    helper = tmp_path / "helper.sh"
    helper.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    helper.chmod(0o755)
    for key, value in {
        "core.repositoryformatversion": "1",
        "extensions.partialClone": "origin",
        "remote.origin.promisor": "true",
        "remote.origin.url": "ssh://host.invalid/x",
        "core.sshCommand": str(helper),
        "protocol.ssh.allow": "always",
    }.items():
        _git(agent, "config", key, value)

    # Control: without the overrides the listing goes to the remote.
    subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=agent, capture_output=True,
    )
    assert marker.exists()
    marker.unlink()

    data = _create_archive(agent)

    assert not marker.exists()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        assert {"template.yaml", "sub/new.txt"} <= set(tar.getnames())
