"""The agent's `scripts` folder takes the owner tier to change
(trinity-enterprise#1579).

A share covers the agent's files except credentials, runtime config, its
instructions and its `scripts` folder: the folder at the top of the home where
agents keep the scripts their skills run. The rule is by name in the one path
policy (`file_path_policy.RUN_FOLDERS`, vendored three times), so it holds at
every place that applies the policy:

* the backend, on the path as named, for the Files routes and the Files tab;
* the agent server, which also holds the folder a `scripts` link leads to;
* the turn guard, for a turn rated below the owner (a shared person's chat).

The agent's top-level `voice-agent-system-prompt.md` takes the owner tier too.

Related flows: docs/memory/feature-flows/file-browser.md,
docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from services import file_path_policy as policy
from services.agent_service import files

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_ROUTER = _REPO / "docker/base-image/agent_server/routers/files.py"
_HOOKS = _REPO / "docker/base-image/hooks"
A = "agent-a"
HOME = policy.HOME

IN_FOLDER = ["scripts/report.py", "scripts/helper.py", "scripts/lib/util.py",
             "scripts/__pycache__/report.cpython-313.pyc", "scripts"]
OUTSIDE = ["notes/a.md", "notes/scripts/a.py", "scripts.md", "scriptsx/a.py", "data/report.csv",
           "uploads/brief.txt", "memory/today.md"]


# ---- the policy ------------------------------------------------------------------------------------

@pytest.mark.parametrize("rel", IN_FOLDER)
@pytest.mark.parametrize("verb", [policy.WRITE, policy.DELETE])
def test_the_scripts_folder_is_owner_tier_to_change(rel, verb):
    assert policy.decide(policy.SHARE, verb, rel) == policy.Verdict(False, policy.OWNER_TIER)
    assert policy.decide(policy.KEY, verb, rel) == policy.Verdict(False, policy.PROTECTED)
    assert policy.decide(policy.OWNER, verb, rel).allowed


@pytest.mark.parametrize("spelling", ["./scripts/helper.py", "scripts//helper.py", "notes/../scripts/helper.py",
                                      f"{HOME}/scripts/helper.py", f"//{HOME}/scripts/helper.py", "scripts/"])
def test_every_spelling_of_it_is_held(spelling):
    assert not policy.decide(policy.SHARE, policy.WRITE, spelling).allowed


@pytest.mark.parametrize("rel", OUTSIDE)
def test_other_files_are_changed_as_before(rel):
    for verb in (policy.WRITE, policy.DELETE):
        assert policy.decide(policy.SHARE, verb, rel).allowed
        assert policy.decide(policy.KEY, verb, rel).allowed


@pytest.mark.parametrize("rel", IN_FOLDER[:-1])
def test_reading_the_folder_stays_open(rel):
    assert policy.decide(policy.SHARE, policy.READ, rel).allowed
    assert policy.decide(policy.KEY, policy.READ, rel).allowed


def test_the_files_tab_marks_it():
    assert policy.restricted_verbs(policy.SHARE, "scripts", is_dir=True) == [policy.WRITE, policy.DELETE]
    assert policy.restricted_verbs(policy.SHARE, "scripts/report.py") == [policy.WRITE, policy.DELETE]
    assert policy.restricted_verbs(policy.KEY, "scripts/report.py") == [policy.WRITE, policy.DELETE]
    assert policy.restricted_verbs(policy.OWNER, "scripts/report.py") == []
    assert policy.restricted_verbs(policy.SHARE, "notes/scripts/a.py") == []


def test_the_voice_prompt_file_is_owner_tier_to_change():
    for verb in (policy.WRITE, policy.DELETE):
        assert not policy.decide(policy.SHARE, verb, "voice-agent-system-prompt.md").allowed
        assert policy.decide(policy.OWNER, verb, "voice-agent-system-prompt.md").allowed
    assert policy.decide(policy.SHARE, policy.READ, "voice-agent-system-prompt.md").allowed
    assert policy.decide(policy.SHARE, policy.WRITE, "notes/voice-agent-system-prompt.md").allowed


def test_where_a_scripts_link_leads_is_held(tmp_path):
    home = Path(os.path.realpath(tmp_path)) / "home"
    (home / "data/py").mkdir(parents=True)
    assert policy.run_folder_targets(str(home), os.path.realpath) == ()
    (home / "scripts").symlink_to(home / "data/py")
    linked = policy.run_folder_targets(str(home), os.path.realpath)
    assert linked == (str(home / "data/py"),)
    held = lambda rel, verb=policy.WRITE: policy.in_run_folder(rel, str(home), verb=verb, linked=linked)
    assert held("data/py/helper.py") and held("scripts/helper.py") and held("data", policy.DELETE)
    assert not held("data/other.csv") and not held("data", policy.WRITE)


def test_a_name_that_cannot_be_resolved_holds_the_whole_home():
    def broken(path):
        raise OSError("unreadable")
    linked = policy.run_folder_targets(HOME, broken)
    assert linked == (HOME,)
    assert policy.in_run_folder("notes/a.md", HOME, linked=linked)


# ---- the agent server ------------------------------------------------------------------------------

def _load_router():
    spec = importlib.util.spec_from_file_location("_test1579_scripts_agent_files", str(_ROUTER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def agent(tmp_path, monkeypatch):
    """A temporary home with a scripts folder, notes, a link from the notes
    into the scripts, and no allowed commands."""
    mod = _load_router()
    base = (tmp_path / "home").resolve()
    for rel in ("scripts/report.py", "notes/a.md", "data/py/report.py", "uploads/brief.txt"):
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text("old")
    (base / "notes/l").symlink_to(base / "scripts")
    monkeypatch.setattr(mod, "_HOME", base)
    monkeypatch.setattr(mod, "_ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    app = FastAPI()
    app.include_router(mod.router)
    return SimpleNamespace(mod=mod, base=base, client=TestClient(app))


def _put(agent, path, tier=None):
    params = {"path": path} if tier is None else {"path": path, "tier": tier}
    return agent.client.put("/api/files", params=params, json={"content": "new"})


def _mkdir(agent, path, tier):
    return agent.client.post("/api/files/mkdir", params={"path": path, "tier": tier})


def _delete(agent, path, tier):
    return agent.client.delete("/api/files", params={"path": path, "tier": tier})


@pytest.mark.parametrize("tier", ["share", "key", "something-new"])
@pytest.mark.parametrize("path", ["scripts/report.py", "scripts/helper.py", "scripts/lib/util.py"])
def test_the_agent_server_holds_the_folder_below_the_owner(agent, tier, path):
    r = _put(agent, path, tier)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "run_folder", r.text
    assert (agent.base / "scripts/report.py").read_text() == "old"
    assert not (agent.base / "scripts/helper.py").exists()


@pytest.mark.parametrize("tier", ["share", "key"])
def test_a_link_into_the_folder_is_held(agent, tier):
    r = _put(agent, "notes/l/helper.py", tier)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "run_folder", r.text
    assert not (agent.base / "scripts/helper.py").exists()


@pytest.fixture
def linked(agent):
    """`scripts` is a link to `data/py`."""
    (agent.base / "notes/l").unlink()
    for child in (agent.base / "scripts").iterdir():
        child.unlink()
    (agent.base / "scripts").rmdir()
    (agent.base / "scripts").symlink_to(agent.base / "data/py")
    return agent


@pytest.mark.parametrize("tier", ["share", "key"])
def test_the_folder_a_scripts_link_leads_to_is_held(linked, tier):
    for r in (_put(linked, "data/py/helper.py", tier), _put(linked, "data/py/report.py", tier),
              _mkdir(linked, "data/py/sub", tier), _delete(linked, "data/py/report.py", tier),
              _delete(linked, "data", tier)):
        assert r.status_code == 403 and r.json()["detail"]["code"] == "run_folder", r.text
    assert (linked.base / "data/py/report.py").read_text() == "old"
    assert not (linked.base / "data/py/helper.py").exists()
    assert _put(linked, "notes/a.md", tier).status_code == 200


@pytest.mark.parametrize("tier", [None, "owner"])
def test_the_owner_and_the_platforms_writers_change_it(linked, tier):
    assert _put(linked, "data/py/report.py", tier).status_code == 200
    assert (linked.base / "data/py/report.py").read_text() == "new"


def test_the_owner_writes_through_a_scripts_link_at_its_real_place(linked):
    """Like any link that changes a path's class: the named path is refused as
    a link, the real location is written."""
    r = _put(linked, "scripts/report.py", "owner")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "resolved_path_mismatch", r.text
    assert _put(linked, "data/py/report.py", "owner").status_code == 200


@pytest.mark.parametrize("tier", ["share", "key"])
def test_mkdir_and_delete_are_held_the_same_way(agent, tier):
    for r in (_mkdir(agent, "scripts/x", tier), _delete(agent, "scripts/report.py", tier),
              _delete(agent, "scripts", tier)):
        assert r.status_code == 403, r.text
    assert (agent.base / "scripts/report.py").exists() and not (agent.base / "scripts/x").exists()


def test_with_no_scripts_folder_it_cannot_be_made(agent):
    for child in (agent.base / "scripts").iterdir():
        child.unlink()
    (agent.base / "scripts").rmdir()
    assert _mkdir(agent, "scripts", "share").status_code == 403
    assert _put(agent, "scripts/report.py", "share").status_code == 403
    assert not (agent.base / "scripts").exists()


@pytest.mark.parametrize("tier", [None, "owner"])
def test_the_owner_writes_it(agent, tier):
    assert _put(agent, "scripts/report.py", tier).status_code == 200
    assert (agent.base / "scripts/report.py").read_text() == "new"


@pytest.mark.parametrize("tier", ["share", "key"])
def test_the_rest_of_the_home_is_changed_as_before(agent, tier):
    assert _put(agent, "notes/a.md", tier).status_code == 200
    assert _put(agent, "data/py/report.py", tier).status_code == 200
    assert _mkdir(agent, "notes/sub", tier).status_code == 200
    assert _delete(agent, "uploads/brief.txt", tier).status_code == 200


def test_the_refusal_says_why(agent):
    detail = _put(agent, "scripts/helper.py", "share").json()["detail"]
    assert "scripts" in detail["message"] and "owner" in detail["message"]


# ---- the turn guard --------------------------------------------------------------------------------

def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def hook_mod():
    """The hook as the image runs it, its imports served from the repo copies."""
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(_HOOKS))
        lib = _load("lib", _HOOKS / "lib.py")
        mp.setitem(sys.modules, "lib", lib)
        mp.setitem(sys.modules, "file_path_policy", _load("file_path_policy", _HOOKS / "file_path_policy.py"))
        mp.setitem(sys.modules, "command_allow_list", _load("command_allow_list", _HOOKS / "command_allow_list.py"))
        yield _load("_turn_tier_guard_1579_scripts", _HOOKS / "turn-tier-guard.py"), lib


@pytest.fixture
def world(hook_mod, tmp_path, monkeypatch):
    hook, lib = hook_mod
    home = Path(os.path.realpath(tmp_path)) / "home"
    for rel in ("scripts/report.py", "notes/a.md", "data/py/report.py"):
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text("old\n")
    (home / "notes/l").symlink_to(home / "scripts")
    monkeypatch.setattr(hook, "HOME", str(home))
    monkeypatch.setattr(hook, "ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    events = []
    monkeypatch.setattr(lib, "log_event", lambda event, **fields: events.append((event, fields)))
    monkeypatch.setattr(hook, "log_event", lambda event, **fields: events.append((event, fields)))
    return SimpleNamespace(hook=hook, home=home, events=events)


def call(w, monkeypatch, capsys, tool, tool_input, *, tier="share", kind="person", run_id="exec-1", cwd=None):
    """(exit code, what the agent is told, whether the platform was asked)."""
    hook = w.hook
    asked = []
    data = {"tool_name": tool, "tool_input": tool_input, "cwd": cwd or str(w.home)}
    monkeypatch.setattr(hook, "read_stdin_json", lambda: data)
    monkeypatch.setattr(hook, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": run_id} if run_id else {}) if pid != 1 else
        {"AGENT_NAME": A, "TRINITY_MCP_API_KEY": "k"})

    def fake_turn(container, agent_name, run_):
        asked.append(run_)
        return hook.Turn((tier, False, kind, None))
    monkeypatch.setattr(hook, "ask_turn", fake_turn)
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        hook.run_hook(hook.main)
    return exc.value.code, capsys.readouterr().err, bool(asked)


def write(w, monkeypatch, capsys, rel, tool="Write", **kw):
    key = "notebook_path" if tool == "NotebookEdit" else "file_path"
    path = rel if kw.pop("as_typed", False) else f"{w.home}/{rel}"
    return call(w, monkeypatch, capsys, tool, {key: path, "content": "x"}, **kw)


def last_deny(w):
    return [fields for event, fields in w.events if event == "deny"][-1]


@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit", "NotebookEdit"])
@pytest.mark.parametrize("rel", ["scripts/report.py", "scripts/helper.py", "scripts/lib/util.py",
                                 "notes/l/helper.py"])
def test_a_shared_turn_does_not_change_the_scripts_folder(world, monkeypatch, capsys, tool, rel):
    code, said, asked = write(world, monkeypatch, capsys, rel, tool=tool)
    assert code == 2 and asked
    assert world.hook.RUN_FOLDER_OWNER_ONLY in said
    assert last_deny(world)["code"] == "owner_only_run_folder"


@pytest.mark.parametrize("kind", ["person", "visitor", None])
def test_every_turn_rated_below_the_owner_is_held(world, monkeypatch, capsys, kind):
    assert write(world, monkeypatch, capsys, "scripts/helper.py", kind=kind)[0] == 2


def test_a_relative_path_is_read_in_the_home_and_the_working_folder(world, monkeypatch, capsys):
    assert write(world, monkeypatch, capsys, "scripts/helper.py", as_typed=True)[0] == 2
    assert write(world, monkeypatch, capsys, "helper.py", as_typed=True, cwd=f"{world.home}/scripts")[0] == 2


def test_the_owners_turn_changes_it(world, monkeypatch, capsys):
    code, _, asked = write(world, monkeypatch, capsys, "scripts/report.py", tier="owner")
    assert code == 0 and asked


def test_an_unanswered_check_refuses(world, monkeypatch, capsys):
    code, said, _ = write(world, monkeypatch, capsys, "scripts/report.py", tier="unreachable")
    assert code == 2 and world.hook.COULD_NOT_CHECK in said


def test_a_path_outside_the_folder_costs_no_lookup(world, monkeypatch, capsys):
    for rel in ("notes/a.md", "notes/new.md", "data/py/report.py", "uploads/brief.txt"):
        code, _, asked = write(world, monkeypatch, capsys, rel)
        assert code == 0 and not asked, rel


def test_a_shared_turn_reads_the_folder(world, monkeypatch, capsys):
    code, _, asked = call(world, monkeypatch, capsys, "Read", {"file_path": f"{world.home}/scripts/report.py"})
    assert code == 0 and not asked


def test_a_shared_turn_does_not_change_where_a_scripts_link_leads(world, monkeypatch, capsys):
    for child in (world.home / "scripts").iterdir():
        child.unlink()
    (world.home / "scripts").rmdir()
    (world.home / "scripts").symlink_to(world.home / "data/py")
    for rel in ("scripts/helper.py", "data/py/helper.py", "data/py/report.py"):
        code, said, asked = write(world, monkeypatch, capsys, rel)
        assert code == 2 and asked and world.hook.RUN_FOLDER_OWNER_ONLY in said, rel
    assert write(world, monkeypatch, capsys, "data/py/report.py", tier="owner")[0] == 0
    assert write(world, monkeypatch, capsys, "notes/a.md")[0] == 0


def test_a_scripts_link_that_leads_outside_the_home_is_held_there_too(world, monkeypatch, capsys, tmp_path):
    """The folder is held at its real location, inside the home or not."""
    elsewhere = Path(os.path.realpath(tmp_path)) / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "report.py").write_text("old\n")
    for child in (world.home / "scripts").iterdir():
        child.unlink()
    (world.home / "scripts").rmdir()
    (world.home / "scripts").symlink_to(elsewhere)
    for typed in (f"{world.home}/scripts/helper.py", f"{elsewhere}/helper.py", f"{elsewhere}/report.py"):
        code, said, asked = write(world, monkeypatch, capsys, typed, as_typed=True)
        assert code == 2 and asked and world.hook.RUN_FOLDER_OWNER_ONLY in said, typed
    assert write(world, monkeypatch, capsys, f"{elsewhere}/report.py", as_typed=True, tier="owner")[0] == 0
    assert write(world, monkeypatch, capsys, "notes/a.md")[0] == 0


def test_a_file_with_a_second_name_is_not_written(world, monkeypatch, capsys):
    os.link(world.home / "scripts/report.py", world.home / "notes/copy.py")
    code, _, asked = write(world, monkeypatch, capsys, "notes/copy.py")
    assert code == 2 and asked
    assert last_deny(world)["rule"] == "hard_linked_file"
    assert write(world, monkeypatch, capsys, "notes/copy.py", tier="owner")[0] == 0


def test_the_voice_prompt_file_is_held_in_a_shared_turn(world, monkeypatch, capsys):
    code, said, asked = write(world, monkeypatch, capsys, "voice-agent-system-prompt.md")
    assert code == 2 and asked and world.hook.OWNER_ONLY in said


# ---- the backend -----------------------------------------------------------------------------------

class _Response:
    def __init__(self, body, status_code=200):
        self._body, self.status_code, self.text = body, status_code, json.dumps(body)

    def json(self):
        return self._body


_TREE = [{"path": "scripts", "type": "directory", "children": [{"path": "scripts/report.py", "type": "file"}]},
         {"path": "notes/a.md", "type": "file"}, {"path": "uploads", "type": "directory", "children": []}]


@pytest.fixture
def backend(monkeypatch):
    """`files` with one agent, no allowed commands, and the agent server recorded."""
    state = SimpleNamespace(calls=[], audit=[], tier=policy.SHARE, agent_answer=None)
    db = SimpleNamespace(can_user_access_agent=lambda u, a: True,
                         get_guardrails_config=lambda a, strict=False: {})
    monkeypatch.setattr(files, "db", db)
    monkeypatch.setattr(files, "agent_may_reach", lambda *a, **k: True)
    monkeypatch.setattr(files, "_may_reach_for_path", lambda *a, **k: True)
    monkeypatch.setattr(files, "_caller_tier", lambda user, agent_name: state.tier)
    monkeypatch.setattr(files, "get_agent_container", lambda name: SimpleNamespace(
        status="running", id="c-1579", attrs={"Image": "sha256:img-1579"}))

    async def nothing(*a, **k):
        return None

    async def audit(action, request, user, agent_name, path, status, tier, **extra):
        state.audit.append((action, path, status, tier, extra))

    async def agent_call(agent_name, method, path, **kwargs):
        state.calls.append((method, path, kwargs.get("params")))
        if state.agent_answer is not None:
            return state.agent_answer
        return _Response({"success": True, "tree": json.loads(json.dumps(_TREE))})

    async def probe(container, command, timeout=None):
        return {"exit_code": 0, "output": "", "timed_out": False}

    monkeypatch.setattr(files, "container_reload", nothing)
    monkeypatch.setattr(files, "_require_skill_capability", nothing)
    monkeypatch.setattr(files, "_audit_mutation", audit)
    monkeypatch.setattr(files, "agent_http_request", agent_call)
    monkeypatch.setattr(files, "execute_command_in_container", probe)
    for cache in ("_READ_POLICY_PROBE_CACHE", "_WRITE_POLICY_PROBE_CACHE"):
        monkeypatch.setattr(files, cache, {})
    return state


_USER = SimpleNamespace(username="mate", id=9)
_REQ = SimpleNamespace(method="PUT", scope={"path": "/api/agents/agent-a/files"}, client=None,
                       state=SimpleNamespace())


def _write(path):
    return asyncio.run(files.update_agent_file_logic(A, path, "x", _USER, _REQ))


def _mk(path):
    return asyncio.run(files.create_agent_folder_logic(A, path, _USER, _REQ))


def _rm(path):
    return asyncio.run(files.delete_agent_file_logic(A, path, _USER, _REQ))


@pytest.mark.parametrize("call, action", [(_write, "file_write"), (_mk, "file_mkdir"), (_rm, "file_delete")])
@pytest.mark.parametrize("path", ["scripts/report.py", "scripts/helper.py", "scripts"])
def test_the_backend_refuses_a_share_holder_and_says_why(backend, call, action, path):
    with pytest.raises(HTTPException) as exc:
        call(path)
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == policy.OWNER_TIER
    assert exc.value.detail["message"] == files._SHARE_TIER_MESSAGE
    assert "scripts folder" in files._SHARE_TIER_MESSAGE
    assert not backend.calls                       # the agent was never asked
    assert backend.audit == [(f"{action}_refused", path, 403, policy.SHARE, {"code": policy.OWNER_TIER})]


def test_the_backend_refuses_a_key(backend):
    backend.tier = policy.KEY
    with pytest.raises(HTTPException) as exc:
        _write("scripts/helper.py")
    assert exc.value.status_code == 403 and exc.value.detail["code"] == policy.PROTECTED
    assert not backend.calls


def test_the_owner_writes_it_through_the_backend(backend):
    backend.tier = policy.OWNER
    assert _write("scripts/report.py")["success"] is True
    assert backend.calls and backend.calls[-1][2]["path"].endswith("scripts/report.py")


def test_the_files_tab_marks_the_folder_for_a_share_holder(backend):
    tree = asyncio.run(files.list_agent_files_logic(A, HOME, _USER, _REQ))["tree"]
    nodes = {node["path"]: node for node in tree}
    assert nodes["scripts"]["restricted"] == ["write", "delete"]
    assert nodes["scripts"]["children"][0]["restricted"] == ["write", "delete"]
    assert "restricted" not in nodes["notes/a.md"] and "restricted" not in nodes["uploads"]


@pytest.mark.parametrize("call, action", [(_write, "file_write"), (_mk, "file_mkdir"), (_rm, "file_delete")])
def test_the_agent_servers_refusal_is_audited_and_passed_on(backend, call, action):
    """The folder a `scripts` link leads to is known only inside the container."""
    answer = {"detail": {"code": "run_folder", "message": "no"}}
    backend.agent_answer = _Response(answer, status_code=403)
    with pytest.raises(HTTPException) as exc:
        call("data/py/helper.py")
    assert exc.value.status_code == 403 and exc.value.detail == answer["detail"]
    assert backend.audit == [(f"{action}_refused", "data/py/helper.py", 403, policy.SHARE,
                              {"code": "run_folder", "rule": "run_folder"})]
