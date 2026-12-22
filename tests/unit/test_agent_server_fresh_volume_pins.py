"""Fresh agent volume: the boot repair installs the image's exact pins.

A new agent's empty home volume has none of the agent-server packages, so the
per-boot repair in docker/base-image/startup.sh resolved the floors in
agent-server-requirements.txt against PyPI and installed the newest release of
each (and of their transitive dependencies), not the set the image was built
and tested with (agent-image-requirements.txt, #3106).

The repair now passes the exact pins of the packages that are MISSING as pip
constraints. Installed packages get no constraint, so a newer version a
template brought is still left alone.

Driven through the real shell block: it is cut out of startup.sh and run under
bash with a `python3` shim that runs real Python for the inline helper and
records the `python3 -m pip` call instead of installing anything.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_STARTUP = Path(__file__).resolve().parents[2] / "docker" / "base-image" / "startup.sh"
_START = 'echo "Verifying agent-server dependencies..."'
_PIP_LINE = "python3 -m pip install --user --quiet -r /opt/trinity/agent-server-requirements.txt"

_INSTALLED = "pytest"  # importable in the test venv
_MISSING = "trinity-not-a-real-package-xyz"


def _repair_block() -> str:
    text = _STARTUP.read_text()
    start = text.index(_START)
    end = text.index(_PIP_LINE, start)
    end = text.index("\n", end)
    return text[start:end + 1]


def _run_repair(tmp_path: Path, *, image_pins: str | None) -> tuple[list[str], str]:
    opt = tmp_path / "opt"
    opt.mkdir()
    (opt / "agent-server-requirements.txt").write_text("fastapi>=0.141.1\n")
    if image_pins is not None:
        (opt / "agent-image-requirements.txt").write_text(image_pins)

    bindir = tmp_path / "bin"
    bindir.mkdir()
    record = tmp_path / "pip-call"
    shim = bindir / "python3"
    shim.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then\n'
        '  printf "%s\\n" "$@" > "$RECORD"\n'
        "  exit 0\n"
        "fi\n"
        f'exec "{sys.executable}" "$@"\n'
    )
    shim.chmod(0o755)

    app = tmp_path / "app"
    app.mkdir()
    script = _repair_block().replace("/opt/trinity/", f"{opt}/").replace("cd /app ", f"cd {app} ")
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "RECORD": str(record),
           "AGENT_TMPDIR": str(tmpdir)}
    subprocess.run([shutil.which("bash") or "/bin/bash", "-c", "set -e\n" + script],
                   env=env, check=True, capture_output=True, text=True)

    args = record.read_text().split("\n")[:-1]
    assert "-c" in args, f"the repair must pass the image pins as constraints: {args}"
    constraints = Path(args[args.index("-c") + 1]).read_text()
    return args, constraints


def test_missing_packages_are_constrained_to_the_image_pins(tmp_path):
    args, constraints = _run_repair(
        tmp_path,
        image_pins=f"# comment\n{_INSTALLED}==0.0.1\n{_MISSING}==1.2.3  # note\n\n",
    )
    assert args[:4] == ["-m", "pip", "install", "--user"]
    assert "-r" in args and "--upgrade" not in args
    assert constraints.split() == [f"{_MISSING}==1.2.3"]


def test_an_installed_package_gets_no_constraint(tmp_path):
    """A template's newer version must survive: an installed package's pin is
    never passed, so pip has nothing to downgrade it to."""
    _, constraints = _run_repair(tmp_path, image_pins=f"{_INSTALLED}==0.0.1\n")
    assert constraints.strip() == ""


def test_an_unreadable_pins_file_still_runs_the_repair_unconstrained(tmp_path):
    """The helper failing must not stop the agent from booting: the repair
    runs with an empty constraints file, as it did before."""
    args, constraints = _run_repair(tmp_path, image_pins=None)
    assert "-r" in args
    assert constraints == ""
