"""The three copies of the denied-access rules are one file (trinity-enterprise#1636,
architecture.md Invariant #5), and the constants the other files repeat agree with it."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_SOURCE = _REPO / "src/backend/services/denied_access.py"


@pytest.mark.parametrize("copy", ["docker/base-image/hooks/denied_access.py",
                                  "docker/base-image/agent_server/denied_access.py"])
def test_the_copies_are_identical(copy):
    assert (_REPO / copy).read_bytes() == _SOURCE.read_bytes()


@pytest.mark.parametrize("name", ["turn-tier-guard.py", "write-runtime-config.py"])
def test_the_hooks_read_the_file_the_backend_writes(name):
    wanted = re.search(r'^LIST_PATH = "(.+)"$', _SOURCE.read_text(), re.M).group(1)
    found = re.search(r'^DENIED_LIST_PATH = "(.+)"$', (_REPO / "docker/base-image/hooks" / name).read_text(), re.M)
    assert found and found.group(1) == wanted


def test_the_image_carries_the_hooks_copy():
    dockerfile = (_REPO / "docker/base-image/Dockerfile").read_text()
    assert "COPY ./hooks/denied_access.py /opt/trinity/hooks/denied_access.py" in dockerfile
