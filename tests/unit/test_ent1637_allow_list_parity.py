"""One allow-list policy, three copies (trinity-enterprise#1637).

`command_allow_list.py` is vendored byte-identical (architecture.md Invariant
#5): the backend validates a save with it, the guard hook checks each command
with it, the agent server reads the locked folders from it. The agent image
cannot import the backend, so the file is copied, and this test is what keeps
the copies one rule.
"""
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = _REPO / "src/backend/services/command_allow_list.py"
_HOOK = _REPO / "docker/base-image/hooks/command_allow_list.py"
_AGENT_SERVER = _REPO / "docker/base-image/agent_server/command_allow_list.py"


@pytest.mark.parametrize("copy", [_HOOK, _AGENT_SERVER], ids=["hook", "agent-server"])
def test_every_copy_is_byte_identical_to_the_backends(copy):
    assert copy.read_bytes() == _BACKEND.read_bytes(), (
        f"command_allow_list.py drifted: copy src/backend/services/command_allow_list.py to {copy.relative_to(_REPO)}"
    )


def test_it_imports_nothing_from_either_tree():
    """Pure stdlib: the hook runs it under `python3 -I -S`, the agent server by file path."""
    imports = [line.split()[1].split(".")[0] for line in _BACKEND.read_text().splitlines()
               if line.startswith(("import ", "from "))]
    assert set(imports) <= {"hashlib", "json", "os", "posixpath", "re", "stat", "sys", "time", "typing"}, imports
