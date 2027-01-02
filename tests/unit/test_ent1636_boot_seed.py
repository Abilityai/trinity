"""A new container holds the owner's list before its first turn (trinity-enterprise#1636).

`write-runtime-config.py` runs as root at boot, before the agent server starts.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_HOOKS = Path(__file__).resolve().parents[2] / "docker/base-image/hooks"
HELD = {"seq": 4, "paths": ["ledger"], "tools": ["WebFetch"], "applied_to": "abc"}


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rules = _load("_test1636_rules_seed", _HOOKS / "denied_access.py")


@pytest.fixture
def boot(tmp_path, monkeypatch):
    script = _load("_write_runtime_config_1636", _HOOKS / "write-runtime-config.py")
    (tmp_path / "baseline.json").write_text(json.dumps({"max_turns_chat": 200}))
    for name, value in (("BASELINE_PATH", tmp_path / "baseline.json"), ("RUNTIME_PATH", tmp_path / "runtime.json"),
                        ("ALLOW_LIST_PATH", tmp_path / "allow.json"), ("DENIED_LIST_PATH", tmp_path / "denied.json"),
                        ("HOOKS_DIR", _HOOKS)):
        monkeypatch.setattr(script, name, str(value))
    for name in ("command_allow_list", "denied_access"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))

    def run(guardrails):
        monkeypatch.setenv("AGENT_GUARDRAILS", json.dumps(guardrails))
        script.main()
        return Path(script.DENIED_LIST_PATH)
    run.baseline = tmp_path / "baseline.json"
    run.runtime = tmp_path / "runtime.json"
    return run


def test_a_new_container_gets_the_list_it_was_created_with(boot):
    held = rules.load(str(boot({"denied_access": HELD})))
    assert (held["seq"], held["paths"], held["tools"]) == (4, ["ledger"], ["WebFetch"])
    assert "denied_access" not in json.loads(boot.runtime.read_text())


def test_a_file_that_is_already_there_is_never_replaced(boot):
    path = boot({"denied_access": HELD})
    boot({"denied_access": {"seq": 9, "paths": [], "tools": []}})
    assert rules.load(str(path))["seq"] == 4


@pytest.mark.parametrize("guardrails", [{}, {"denied_access": "junk"}, {"denied_access": {"seq": 1, "paths": [1]}}])
def test_a_value_of_the_wrong_shape_leaves_no_file(boot, guardrails):
    """The platform then names a revision this container has not, and a bound
    turn does not start (test_ent1636_spawn.py)."""
    assert not boot(guardrails).exists()


def test_the_list_does_not_wait_for_the_baseline(boot):
    boot.baseline.write_text("{broken")
    assert boot({"denied_access": HELD}).exists()


def test_the_build_checks_the_module():
    smoke = _load("_guard002_smoke_1636", _HOOKS / "guard002-smoke.py")
    assert smoke.DENIED_ACCESS_MODULE == "/opt/trinity/hooks/denied_access.py"
