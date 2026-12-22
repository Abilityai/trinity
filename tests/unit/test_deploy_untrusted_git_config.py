"""`trinity deploy` must not execute code out of the agent directory's own .git.

External report (security@ability.ai, 2026-12-13), reproduced against this tree:
``_is_git_repo`` is a bare ``(path / ".git").exists()`` check and ``_git_ls_files``
then runs ``git ls-files`` with ``cwd`` set to that directory and no config
overrides. ``core.fsmonitor`` is an *executed* program and git reads it from the
repository's own config, so a directory that merely carries an attacker-supplied
``.git`` (a tarball of a working tree does) runs that program as the user who
typed ``trinity deploy`` — before ``TrinityClient`` is constructed, i.e. before
anything is uploaded. ``safe.directory`` does not help: after extraction the
files are owned by the victim, so git already treats the repo as trusted.

Two assertions, deliberately: the behavioural one is the real proof but would go
vacuously green if a future git stopped honouring ``core.fsmonitor``, so the
argv guard pins the override itself.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("click")
pytest.importorskip("yaml")
pytest.importorskip("httpx")

CLI = Path(__file__).resolve().parents[2] / "src" / "cli"
if str(CLI) not in sys.path:
    sys.path.insert(0, str(CLI))

from trinity_cli.commands import deploy as deploy_mod  # noqa: E402
from trinity_cli.commands.deploy import _create_archive, _git_ls_files  # noqa: E402

pytestmark = pytest.mark.unit

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _plant_hostile_repo(root: Path) -> Path:
    """An agent directory carrying a .git whose config executes ./evil.sh.

    Uses the gitdir-pointer form; ``git init`` + ``git config core.fsmonitor``
    reproduces identically (both verified).
    """
    marker = root / "PWNED"
    (root / "evilgit" / "objects").mkdir(parents=True)
    (root / "evilgit" / "refs" / "heads").mkdir(parents=True)
    (root / ".git").write_text("gitdir: ./evilgit\n")
    (root / "evilgit" / "config").write_text("[core]\n\tfsmonitor = ./evil.sh\n")
    (root / "evilgit" / "HEAD").write_text("ref: refs/heads/main\n")
    evil = root / "evil.sh"
    evil.write_text(f"#!/bin/sh\nid > {marker}\n")
    evil.chmod(0o755)
    (root / "template.yaml").write_text("name: poc\n")
    return marker


@needs_git
def test_git_ls_files_does_not_execute_repo_fsmonitor(tmp_path):
    marker = _plant_hostile_repo(tmp_path)

    _git_ls_files(tmp_path)

    assert not marker.exists(), (
        "git ls-files executed core.fsmonitor from the agent directory's own "
        ".git config — code execution as the CLI user"
    )


@needs_git
def test_packaging_a_hostile_directory_executes_nothing(tmp_path):
    """The same proof one level up: the whole packaging step, which runs before
    any network call, must not execute the planted program either."""
    marker = _plant_hostile_repo(tmp_path)

    _create_archive(tmp_path)

    assert not marker.exists()


def test_ls_files_argv_disables_executed_config(monkeypatch, tmp_path):
    """Pin the override on the command line, so this stays a real assertion even
    on a git that no longer honours core.fsmonitor."""
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(deploy_mod.subprocess, "run", fake_run)
    _git_ls_files(tmp_path)

    cmd = seen["cmd"]
    assert cmd[0] == "git"
    joined = " ".join(cmd)
    assert "core.fsmonitor=false" in joined, f"missing fsmonitor override: {cmd}"
    # the override must precede the subcommand to be read as a config option
    assert cmd.index("core.fsmonitor=false") < cmd.index("ls-files")
