"""Build and test files take the owner tier to change: what only the disk shows,
in a turn (trinity-enterprise#1967).

Drives `docker/base-image/hooks/turn-tier-guard.py` the way Claude Code does
(stdin JSON, exit 0 = allow, 2 = deny) against a temp home, with the
platform's answer stubbed and the hook's imports served from this worktree's
`docker/base-image/hooks` (prepended to `sys.path`, and the three modules put in
`sys.modules` by path), never from `/opt/trinity/hooks`.

Below the owner, a turn may not overwrite an existing file with an execute bit,
nor change a file that a link with a held name leads to, wherever in the home
that link lies. The check is one bounded walk of the home
(`command_allow_list.held_link_targets`), shared with the agent server; a walk
that runs out of time or meets a folder it cannot read refuses the write.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_HOOKS = _REPO / "docker/base-image/hooks"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mods():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(_HOOKS))
        lib = _load("lib", _HOOKS / "lib.py")
        acl = _load("command_allow_list", _HOOKS / "command_allow_list.py")
        policy = _load("file_path_policy", _HOOKS / "file_path_policy.py")
        mp.setitem(sys.modules, "lib", lib)
        mp.setitem(sys.modules, "file_path_policy", policy)
        mp.setitem(sys.modules, "command_allow_list", acl)
        yield _load("_turn_tier_guard_1967", _HOOKS / "turn-tier-guard.py"), lib, acl, policy


@pytest.fixture
def world(mods, tmp_path, monkeypatch):
    hook, lib, acl, policy = mods
    home = Path(os.path.realpath(tmp_path)) / "home"
    for rel, text in (("notes/a.md", "a\n"), ("proj/build/rules", "all:\n\ttrue\n"),
                      ("shared/rules", "all:\n\ttrue\n"), ("tools/deploy.sh", "#!/bin/sh\ntrue\n"),
                      (".git/hooks/x", "x\n")):
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text(text)
    os.chmod(home / "tools/deploy.sh", 0o755)
    (home / "proj/Makefile").symlink_to(home / "proj/build/rules")
    (home / "other").mkdir()
    (home / "other/Makefile").symlink_to(home / "shared/rules")       # a link in another folder
    monkeypatch.setattr(hook, "HOME", str(home))
    monkeypatch.setattr(hook, "ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    events = []
    monkeypatch.setattr(lib, "log_event", lambda event, **fields: events.append((event, fields)))
    monkeypatch.setattr(hook, "log_event", lambda event, **fields: events.append((event, fields)))

    class World:
        pass
    w = World()
    w.hook, w.acl, w.policy, w.home, w.events = hook, acl, policy, home, events
    return w


def write(w, monkeypatch, capsys, rel, tool="Write", tier="share"):
    hook = w.hook
    asked = []
    data = {"tool_name": tool, "cwd": str(w.home),
            "tool_input": {"file_path": f"{w.home}/{rel}", "content": "x",
                           "old_string": "a", "new_string": "b"}}
    monkeypatch.setattr(hook, "read_stdin_json", lambda: data)
    monkeypatch.setattr(hook, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": "exec-1"} if pid != 1 else
        {"AGENT_NAME": "agent-a", "TRINITY_MCP_API_KEY": "k"}))

    def fake_turn(container, agent, run_):
        asked.append(run_)
        return hook.Turn((tier, False, "person", None))
    monkeypatch.setattr(hook, "ask_turn", fake_turn)
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        hook.run_hook(hook.main)
    return exc.value.code, capsys.readouterr().err, bool(asked)


def _rules(w):
    return [fields.get("rule") for event, fields in w.events if event == "deny"]


@pytest.mark.parametrize("tool", ["Write", "Edit"])
@pytest.mark.parametrize("rel", ["proj/build/rules",      # the target of a held link beside it
                                 "shared/rules",          # the target of a held link in another folder
                                 "tools/deploy.sh"])      # an existing executable file
def test_a_below_owner_turn_does_not_change_it(world, monkeypatch, capsys, tool, rel):
    code, said, asked = write(world, monkeypatch, capsys, rel, tool)
    assert code == 2 and asked, rel
    assert "owner" in said
    assert _rules(world)[-1] == world.hook.TOOL_LOADED


@pytest.mark.parametrize("rel", ["proj/build/rules", "shared/rules", "tools/deploy.sh"])
def test_the_owner_turn_does(world, monkeypatch, capsys, rel):
    code, _, _ = write(world, monkeypatch, capsys, rel, tier="owner")
    assert code == 0


@pytest.mark.parametrize("rel", ["notes/a.md", "notes/new.md", "proj/build/other"])
def test_an_ordinary_file_costs_no_lookup(world, monkeypatch, capsys, rel):
    code, _, asked = write(world, monkeypatch, capsys, rel)
    assert (code, asked) == (0, False), rel


def test_a_folder_the_walk_cannot_read_refuses(world, monkeypatch, capsys):
    locked = world.home / "locked"
    locked.mkdir()
    os.chmod(locked, 0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running as a user that reads any folder")
        code, _, asked = write(world, monkeypatch, capsys, "notes/a.md")
    finally:
        os.chmod(locked, 0o755)
    assert code == 2 and asked
    assert _rules(world)[-1] == world.hook.TOOL_LOADED


def test_a_walk_out_of_time_refuses(world, monkeypatch, capsys):
    monkeypatch.setattr(world.acl, "TOOL_LOADED_SECONDS", 0.0)
    code, _, asked = write(world, monkeypatch, capsys, "notes/a.md")
    assert code == 2 and asked


# ---- the shared helper -------------------------------------------------------------------------

def test_the_walk_skips_git_and_finds_every_held_link(world):
    (world.home / ".git/Makefile").symlink_to(world.home / "notes/a.md")
    targets = world.acl.held_link_targets(str(world.home), world.policy.is_code_loader)
    assert set(targets) == {str(world.home / "proj/build/rules"), str(world.home / "shared/rules")}


def test_the_rule_for_each_case(world):
    acl, home = world.acl, world.home
    targets = acl.held_link_targets(str(home), world.policy.is_code_loader)
    assert acl.tool_loaded_rule(str(home / "shared/rules"), targets) == acl.TOOL_LINK_TARGET
    assert acl.tool_loaded_rule(str(home / "tools/deploy.sh"), targets) == acl.TOOL_EXECUTABLE
    assert acl.tool_loaded_rule(str(home / "notes/a.md"), targets) is None
    assert acl.tool_loaded_rule(str(home / "notes/a.md"), None) == acl.TOOL_NOT_CHECKED


def test_a_held_folder_link_holds_what_is_under_its_target(world):
    acl, home = world.acl, world.home
    (home / "vendor/nm/x").mkdir(parents=True)
    (home / "app").mkdir()
    (home / "app/node_modules").symlink_to(home / "vendor/nm")
    targets = acl.held_link_targets(str(home), world.policy.is_code_loader)
    assert acl.tool_loaded_rule(str(home / "vendor/nm/x/index.js"), targets) == acl.TOOL_LINK_TARGET


def test_the_walk_does_not_enter_a_held_folder(world):
    """A write inside a held folder is refused by its name, so the walk does not
    open it: an unreadable `node_modules` does not fail the walk, and a held
    link at the top of it is still found."""
    acl, home = world.acl, world.home
    (home / "shared2").mkdir()
    (home / "app2/node_modules/pkg").mkdir(parents=True)
    (home / "app2/node_modules/pkg/index.js").write_text("x")
    (home / "app2/Makefile").symlink_to(home / "shared2")
    locked = home / "app2/node_modules"
    locked.chmod(0)
    try:
        targets = acl.held_link_targets(str(home), world.policy.is_code_loader)
    finally:
        locked.chmod(0o755)
    assert targets is not None
    assert str(home / "shared2") in targets


def test_an_unreadable_free_folder_still_fails_the_walk(world):
    acl, home = world.acl, world.home
    (home / "private/x").mkdir(parents=True)
    (home / "private").chmod(0)
    try:
        assert acl.held_link_targets(str(home), world.policy.is_code_loader) is None
    finally:
        (home / "private").chmod(0o755)
