"""#5416 — the agent server's code under /app is root-owned in the agent image.

Every agent turn runs as `developer`. The agent server under /app builds each
turn's command line, the OpenCode turn configuration and the /health guardrail
fields, so while `developer` owned /app a turn could rewrite that code and the
change ran again after a restart. The image now copies /app as root, makes it
read-only for everyone else, compiles its bytecode at build (so nothing writes
`__pycache__` at run time), and its last build step,
`docker/base-image/agent-server-selftest.sh`, fails the build unless /app is
root-owned and not writable by `developer`, the bytecode is current, and the
agent server starts from those files and answers /health.

The proof is the image build itself (the self-test runs in it). This file pins
the Dockerfile wiring so none of it can be dropped quietly.

Module under test: docker/base-image/Dockerfile,
docker/base-image/agent-server-selftest.sh.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_BASE = _ROOT / "docker" / "base-image"
_DOCKERFILE = (_BASE / "Dockerfile").read_text()
_SELFTEST = _BASE / "agent-server-selftest.sh"
_SELFTEST_IN_IMAGE = "/opt/trinity/agent-server-selftest.sh"


def _instructions() -> list[str]:
    lines = [line for line in _DOCKERFILE.splitlines() if not line.lstrip().startswith("#")]
    joined = re.sub(r"\\\n", " ", "\n".join(lines))
    return [line.strip() for line in joined.splitlines() if line.strip()]


def _user_at(ins: list[str], index: int) -> str:
    users = [x for x in ins[:index] if x.startswith("USER ")]
    return users[-1] if users else "USER root"


def _copies_into_app(ins: list[str]) -> list[int]:
    return [i for i, x in enumerate(ins) if x.startswith("COPY ") and re.search(r"\s/app(/\S*)?$", x)]


def test_everything_copied_into_app_is_root_owned():
    ins = _instructions()
    copies = _copies_into_app(ins)
    destinations = sorted(ins[i].split()[-1] for i in copies)
    assert destinations == ["/app/agent-server.py", "/app/agent_server", "/app/startup.sh"], destinations
    for i in copies:
        assert ins[i].startswith("COPY --chown=root:root "), ins[i]


def test_no_step_gives_app_to_the_agent_user():
    for x in _instructions():
        if x.startswith("RUN ") and "/app" in x:
            assert not re.search(r"chown\s+(-\S+\s+)*developer", x), x
            for grant in ("a+w", "o+w", "g+w", "+w ", "777", "666", "775", "664"):
                assert grant not in x, (grant, x)


def test_app_is_made_read_only_and_compiled_after_the_last_copy_as_root():
    ins = _instructions()
    last_copy = max(_copies_into_app(ins))
    step = next(i for i, x in enumerate(ins) if x.startswith("RUN chown -R root:root /app"))
    assert step > last_copy
    assert _user_at(ins, step) == "USER root"
    run = ins[step]
    assert "chmod -R u=rwX,go=rX /app" in run
    assert "chmod 0755 /app/startup.sh /app/agent-server.py" in run
    assert "python3 -m compileall -q /app/agent_server" in run


def test_the_self_test_is_the_last_build_step_and_runs_as_the_agent_user():
    ins = _instructions()
    copy = ins.index(f"COPY --chown=root:root ./agent-server-selftest.sh {_SELFTEST_IN_IMAGE}")
    run = next(i for i, x in enumerate(ins)
               if x.startswith(f"RUN runuser -u developer -- /bin/bash {_SELFTEST_IN_IMAGE} && "))
    # The script does not stay in the image.
    assert ins[run].endswith(f"rm -f {_SELFTEST_IN_IMAGE}")
    assert copy < run
    assert _user_at(ins, run) == "USER root", "runuser needs root; the script itself runs as developer"
    # Last step that changes the image, so it checks the image as shipped.
    assert not [x for x in ins[run + 1:] if x.split(" ", 1)[0] in ("RUN", "COPY", "ADD")]
    # Invariant #17: the image still ends as the non-root user.
    assert ins.index("USER developer", run) < len(ins) - 1
    assert ins[-1].startswith("CMD ")


def test_the_self_test_checks_what_it_says():
    text = _SELFTEST.read_text()
    assert text.startswith("#!/bin/bash\n")
    assert "set -euo pipefail" in text
    assert "APP_DIR=/app" in text
    # 1. owner and writability, read as the agent user
    assert '[ "$(id -u)" != "0" ] || fail' in text
    assert 'find "$APP_DIR" \\( ! -user root -o ! -group root \\) -print -quit' in text
    assert 'find "$APP_DIR" -writable -print -quit' in text
    # 2. bytecode current (compileall as this user can only fail on a write)
    assert 'python3 -m compileall -q "$APP_DIR/agent_server"' in text
    # 3. the server starts from /app and answers /health as healthy
    assert 'python3 "$APP_DIR/agent-server.py"' in text
    assert '/health"' in text and '"status") != "healthy"' in text
    # 4. nothing left behind for the image
    assert 'diff -q "$work/before" "$work/after"' in text
