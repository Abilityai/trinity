"""trinity-enterprise#1382: an OpenCode agent's read-only mode is decided by the
root-owned file, not the copy the agent can rewrite.

The backend writes `/opt/trinity/read-only-config.json` as root (0444,
trinity-enterprise#787) and a home copy at `~/.trinity/read-only-config.json`
that the agent owns. `read-only-guard.py` and Codex read the root file while it
exists and the home copy only while it is missing. OpenCode read the home copy
alone, so an agent could take itself out of read-only mode by rewriting it.

Both path constants are patched in every case here. The older `_read_only`
helper in `test_lilu257_opencode_runtime.py` patches the home one only, and
would pass against a home-only reader on any machine with no root file.

Related flows: docs/memory/feature-flows/opencode-runtime.md
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
from pathlib import Path

import pytest

from agent_server.services import opencode_runtime  # noqa: E402

pytestmark = pytest.mark.unit

_HOOKS = Path(__file__).resolve().parents[2] / "docker" / "base-image" / "hooks"
_ENABLED = {"enabled": True, "blocked_patterns": ["*.py"]}
_DISABLED = {"enabled": False}
_CORRUPT = object()


def _files(monkeypatch, tmp_path, *, root, home):
    """Point both constants into `tmp_path`; `None` leaves that file absent."""
    root_path, home_path = tmp_path / "opt" / "read-only-config.json", tmp_path / "home" / "read-only-config.json"
    for path, content in ((root_path, root), (home_path, home)):
        if content is None:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json" if content is _CORRUPT else json.dumps(content))
    monkeypatch.setattr(opencode_runtime, "_ROOT_READ_ONLY_CONFIG", root_path)
    monkeypatch.setattr(opencode_runtime, "_READ_ONLY_CONFIG", home_path)


@pytest.mark.parametrize("root, home, expected", [
    (_ENABLED, _DISABLED, True),    # the agent rewrote its copy: the root file still decides
    (_ENABLED, None, True),         # the agent deleted its copy
    (_DISABLED, _ENABLED, False),   # the root file says writable
    (None, _ENABLED, True),         # no root file yet (before the start-time sync): the home copy decides
    (None, _DISABLED, False),
], ids=["root-on-home-off", "root-on-home-gone", "root-off-home-on", "root-missing-home-on",
        "root-missing-home-off"])
def test_the_root_file_decides_while_it_exists(monkeypatch, tmp_path, root, home, expected):
    _files(monkeypatch, tmp_path, root=root, home=home)
    assert opencode_runtime._is_read_only() is expected


def test_a_corrupt_root_file_fails_open_and_is_logged(monkeypatch, tmp_path, caplog):
    """Parity with `read-only-guard.py` and Codex, which fail open on a corrupt
    file and log it. It does not fall back to the home copy: the root file
    exists, so it is the one that decides."""
    _files(monkeypatch, tmp_path, root=_CORRUPT, home=_ENABLED)
    with caplog.at_level(logging.WARNING, logger=opencode_runtime.logger.name):
        assert opencode_runtime._is_read_only() is False
    assert any("read-only config malformed" in r.getMessage() for r in caplog.records)


def test_fresh_install_no_file_anywhere_is_writable_and_silent(monkeypatch, tmp_path, caplog):
    _files(monkeypatch, tmp_path, root=None, home=None)
    with caplog.at_level(logging.DEBUG, logger=opencode_runtime.logger.name):
        assert opencode_runtime._is_read_only() is False
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def _turn_config(monkeypatch, tmp_path):
    monkeypatch.setattr(opencode_runtime, "_opencode_root", lambda: str(tmp_path / "oc"))
    monkeypatch.setattr(opencode_runtime, "_shared_config_dir", lambda: str(tmp_path / "shared"))
    monkeypatch.setattr(opencode_runtime, "_load_guardrails", lambda: {})
    turn_dir = opencode_runtime._prepare_turn_config("exec-1382", None, None, env={})
    with open(os.path.join(turn_dir, "opencode", "opencode.json")) as fh:
        return json.load(fh)


def test_the_turn_denies_edits_and_bash_when_only_the_root_file_says_read_only(monkeypatch, tmp_path):
    """The decision reaches the turn: the same `_is_read_only` feeds the per-turn
    config here and `OPENCODE_PERMISSION` in `_execute_opencode`."""
    _files(monkeypatch, tmp_path, root=_ENABLED, home=_DISABLED)
    config = _turn_config(monkeypatch, tmp_path)
    assert config["permission"]["edit"] == "deny"
    assert config["permission"]["bash"] == "deny"


def test_the_turn_is_writable_when_the_root_file_says_so(monkeypatch, tmp_path):
    _files(monkeypatch, tmp_path, root=_DISABLED, home=_ENABLED)
    assert "permission" not in _turn_config(monkeypatch, tmp_path)


def test_the_paths_are_the_ones_the_hook_and_codex_read():
    sys.path.insert(0, str(_HOOKS))
    try:
        spec = importlib.util.spec_from_file_location("ro_guard_1382", _HOOKS / "read-only-guard.py")
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
    finally:
        sys.path.remove(str(_HOOKS))
    from agent_server.services import codex_runtime

    assert str(opencode_runtime._ROOT_READ_ONLY_CONFIG) == guard._CONFIG_PATH
    assert str(opencode_runtime._READ_ONLY_CONFIG) == guard._LEGACY_CONFIG_PATH
    assert opencode_runtime._ROOT_READ_ONLY_CONFIG == codex_runtime._READ_ONLY_CONFIG
    assert opencode_runtime._READ_ONLY_CONFIG == codex_runtime._LEGACY_READ_ONLY_CONFIG


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads through a 000 directory")
@pytest.mark.parametrize("home, expected", [(_ENABLED, True), (_DISABLED, False)])
def test_a_root_path_that_cannot_be_checked_falls_back_to_the_home_copy(monkeypatch, tmp_path, home, expected):
    """`read-only-guard.py` asks `os.path.exists`, which says False when the
    path cannot be checked, and then reads the home copy. `Path.exists()`
    raised instead on Python 3.13 (the image's) and returned False on 3.14, so
    the turn's outcome hung on the interpreter. Same answer as the hook now."""
    _files(monkeypatch, tmp_path, root=None, home=home)
    locked = tmp_path / "locked"
    locked.mkdir()
    monkeypatch.setattr(opencode_runtime, "_ROOT_READ_ONLY_CONFIG", locked / "read-only-config.json")
    locked.chmod(0o000)
    try:
        assert opencode_runtime._is_read_only() is expected
    finally:
        locked.chmod(0o755)
