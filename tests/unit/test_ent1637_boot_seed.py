"""The container holds the owner's allowed commands before its first turn
(trinity-enterprise#1637).

`write-runtime-config.py` runs as root at boot, before the agent server starts.
It writes the list file from `AGENT_GUARDRAILS` when the container has none: a
new container would otherwise run with the allowed commands' folders unlocked
until the backend's next write. It never replaces a file that is there.
"""
import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_HOOKS = _REPO / "docker/base-image/hooks"
PLAIN = {"program": "resources/search/run.sh", "script": None, "options": []}


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


acl = _load("_test1637_acl_seed", _HOOKS / "command_allow_list.py")


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """The boot script pointed at temp files, with the hooks folder the repo's."""
    script = _load("_write_runtime_config_1637", _HOOKS / "write-runtime-config.py")
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"max_turns_chat": 200, "extra_bash_deny": []}))
    monkeypatch.setattr(script, "BASELINE_PATH", str(baseline))
    monkeypatch.setattr(script, "RUNTIME_PATH", str(tmp_path / "runtime.json"))
    monkeypatch.setattr(script, "ALLOW_LIST_PATH", str(tmp_path / "command-allow-list.json"))
    monkeypatch.setattr(script, "HOOKS_DIR", str(_HOOKS))
    monkeypatch.delitem(sys.modules, "command_allow_list", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))

    def run(guardrails):
        if guardrails is None:
            monkeypatch.delenv("AGENT_GUARDRAILS", raising=False)
        else:
            monkeypatch.setenv("AGENT_GUARDRAILS", json.dumps(guardrails))
        assert script.main() == 0
        return Path(script.ALLOW_LIST_PATH)
    run.script, run.baseline = script, baseline
    return run


def test_a_new_container_gets_the_list_it_was_created_with(boot):
    path = boot({"max_turns_chat": 50, "allowed_commands": {"seq": 4, "entries": [PLAIN]}})
    held = acl.load(str(path))
    assert (held["seq"], held["entries"], held["rev"]) == (4, [PLAIN], acl.revision([PLAIN]))
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o444


def test_a_file_that_is_already_there_is_never_replaced(boot):
    """The backend's last write may be newer than the env this container was created with."""
    path = boot({"allowed_commands": {"seq": 4, "entries": [PLAIN]}})
    other = {"program": "tools/other.sh", "script": None, "options": []}
    boot({"allowed_commands": {"seq": 9, "entries": [other]}})
    assert acl.load(str(path))["entries"] == [PLAIN]


@pytest.mark.parametrize("guardrails", [None, {}, {"max_turns_chat": 50}, {"allowed_commands": "junk"},
                                        {"allowed_commands": {"seq": "x", "entries": [PLAIN]}}])
def test_with_no_list_no_file_is_written(boot, guardrails):
    assert not boot(guardrails).exists()


def test_the_other_guardrails_are_written_as_before(boot, tmp_path):
    boot({"max_turns_chat": 50, "extra_bash_deny": ["drop table"],
          "allowed_commands": {"seq": 1, "entries": [PLAIN]}})
    runtime = json.loads((tmp_path / "runtime.json").read_text())
    assert runtime["max_turns_chat"] == 50 and runtime["extra_bash_deny"] == ["drop table"]
    assert "allowed_commands" not in runtime


def test_the_three_files_name_one_path():
    script = _load("_write_runtime_config_1637b", _HOOKS / "write-runtime-config.py")
    assert script.ALLOW_LIST_PATH == acl.LIST_PATH


def test_the_image_ships_the_module_root_owned_and_checks_it_at_build():
    dockerfile = (_REPO / "docker/base-image/Dockerfile").read_text()
    assert "COPY ./hooks/command_allow_list.py /opt/trinity/hooks/command_allow_list.py" in dockerfile
    assert "chmod 0555 /opt/trinity/hooks/*.py" in dockerfile and "chown -R root:root /opt/trinity" in dockerfile
    smoke = _load("_guard002_smoke_1637", _HOOKS / "guard002-smoke.py")
    assert smoke.ALLOW_LIST_MODULE == "/opt/trinity/hooks/command_allow_list.py"


def test_the_list_is_written_even_when_the_baseline_cannot_be_read(boot, monkeypatch):
    """Without the file the listed folders are not locked in the agent, so its
    write does not wait on anything else this script does."""
    boot.baseline.write_text("{broken")
    monkeypatch.setenv("AGENT_GUARDRAILS", json.dumps({"allowed_commands": {"seq": 5, "entries": [PLAIN]}}))
    assert boot.script.main() == 1
    held = acl.load(boot.script.ALLOW_LIST_PATH)
    assert (held["seq"], held["entries"]) == (5, [PLAIN])
