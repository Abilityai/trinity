"""The Files routes keep an allowed command's folders at owner tier
(trinity-enterprise#1637).

While an agent holds commands its owner allows for every turn, a share holder
and a key may read the folders those commands run from, and may not write,
create or delete there: not in a limited turn (the guard), and not through the
Files tab or API in any turn (here). Two places hold it:

* the backend decides on the path as named, with the locks of the STORED list,
  marks the Files tab's nodes, and hands the caller's tier to the agent server;
* the agent server, which sees where links really lead, refuses a share- or
  key-tier change inside a folder locked as RESOLVED, and a write to a file
  that has a second name.

The shell snapshot folder (`.claude/shell-snapshots`, sourced before every
command) is owner tier on these routes with or without a list.

Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from services import command_allow_list as acl
from services import file_path_policy as policy
from services.agent_service import files

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_ROUTER = _REPO / "docker/base-image/agent_server/routers/files.py"
A = "agent-a"
PLAIN = {"program": "resources/search/run.sh", "script": None, "options": []}
INTERP = {"program": "venv/bin/python", "script": "tools/search.py", "options": []}
STORED = {"allowed_commands": {"seq": 1, "entries": [PLAIN, INTERP]}}
SNAPSHOT = ".claude/shell-snapshots/snapshot-bash-1-abc.sh"


# ---- the backend: the decision on the name, the marks, the tier handed on -----------------------

class _Response:
    def __init__(self, body, status_code=200):
        self._body, self.status_code, self.text = body, status_code, json.dumps(body)

    def json(self):
        return self._body


@pytest.fixture
def backend(monkeypatch):
    """`files` with one agent, a stored list, and the agent server recorded."""
    state = SimpleNamespace(cfg=dict(STORED), calls=[], audit=[], tier=policy.SHARE,
                            tree=[{"path": "resources/search", "type": "directory", "children": [
                                {"path": "resources/search/run.sh", "type": "file"}]},
                                {"path": "notes/a.md", "type": "file"}])
    db = SimpleNamespace(can_user_access_agent=lambda u, a: True,
                         get_guardrails_config=lambda a, strict=False: state.cfg)
    monkeypatch.setattr(files, "db", db)
    monkeypatch.setattr(files, "agent_may_reach", lambda *a, **k: True)
    monkeypatch.setattr(files, "_may_reach_for_path", lambda *a, **k: True)
    monkeypatch.setattr(files, "_caller_tier", lambda user, agent: state.tier)
    monkeypatch.setattr(files, "get_agent_container", lambda name: SimpleNamespace(status="running"))

    async def nothing(*a, **k):
        return None

    async def verified(*a, **k):
        return True

    async def audit(action, request, user, agent, path, status, tier, **extra):
        state.audit.append((action, path, status, tier, extra))

    async def agent(agent_name, method, path, **kwargs):
        state.calls.append((method, path, kwargs.get("params")))
        if state.agent_answer is not None:
            return state.agent_answer
        return _Response({"success": True, "tree": json.loads(json.dumps(state.tree))})
    state.agent_answer = None
    monkeypatch.setattr(files, "container_reload", nothing)
    monkeypatch.setattr(files, "_require_skill_capability", nothing)
    monkeypatch.setattr(files, "_refuse_share_write_on_unverified_image", verified)
    monkeypatch.setattr(files, "_audit_mutation", audit)
    monkeypatch.setattr(files, "agent_http_request", agent)
    return state


_USER = SimpleNamespace(username="mate", id=9)
_REQ = SimpleNamespace(method="PUT", scope={"path": "/api/agents/agent-a/files"}, client=None, state=SimpleNamespace())


def _write(path):
    return asyncio.run(files.update_agent_file_logic(A, path, "x", _USER, _REQ))


def _mkdir(path):
    return asyncio.run(files.create_agent_folder_logic(A, path, _USER, _REQ))


def _delete(path):
    return asyncio.run(files.delete_agent_file_logic(A, path, _USER, _REQ))


def _refused(call, path):
    with pytest.raises(HTTPException) as exc:
        call(path)
    assert exc.value.status_code == 403
    return exc.value.detail


@pytest.mark.parametrize("tier", [policy.SHARE, policy.KEY])
@pytest.mark.parametrize("call, path", [
    (_write, "resources/search/run.sh"), (_write, "resources/search/new.py"), (_mkdir, "resources/search/lib"),
    (_delete, "resources/search/run.sh"), (_delete, "resources/search"), (_delete, "resources"),
    (_write, "venv/lib/python3.13/site-packages/zz.pth"), (_write, "tools/search.py"),
    (_write, "bin/jq"), (_write, ".curlrc"), (_mkdir, ".cache/uv"), (_delete, ".npm"),
    (_write, "package.json"), (_write, "resources/package.json"), (_delete, "resources/package.json"),
])
def test_a_share_holder_and_a_key_cannot_change_a_locked_path(backend, tier, call, path):
    backend.tier = tier
    detail = _refused(call, path)
    assert detail["code"] == (policy.OWNER_TIER if tier == policy.SHARE else policy.PROTECTED)
    assert not backend.calls                                   # the agent was never asked
    assert backend.audit[-1][0].endswith("_refused")


def test_the_refusal_says_why_this_folder(backend):
    detail = _refused(_write, "resources/search/new.py")
    assert detail["message"] == ("A command the owner allows for everyone depends on this, so only the owner "
                                 "or an admin changes it.")
    assert backend.audit[-1][4] == {"code": policy.OWNER_TIER, "rule": "allowed_command_folder"}
    other = _refused(_write, "CLAUDE.md")                      # the existing owner-tier text is kept
    assert other["message"] == files._SHARE_TIER_MESSAGE


@pytest.mark.parametrize("call, path", [(_write, ".curlrc"), (_mkdir, ".cache/pip"), (_delete, ".gradle")])
def test_a_hidden_file_at_the_top_of_the_home_gets_its_own_sentence(backend, call, path):
    """It is not in a command's folder, so the folder sentence would not fit."""
    detail = _refused(call, path)
    assert detail["message"] == ("While the owner allows commands for everyone, only the owner or an admin "
                                 "changes hidden files at the top of the agent's home.")
    assert backend.audit[-1][4] == {"code": policy.OWNER_TIER, "rule": "allowed_command_hidden_path"}


def test_the_listing_says_which_lock_holds_a_node(backend):
    """The Files tab words the reason from this, not from a list of its own."""
    backend.tree = [{"path": "resources", "type": "directory", "children": [
        {"path": "resources/search", "type": "directory", "children": [
            {"path": "resources/search/run.sh", "type": "file"}]}]},
        {"path": ".curlrc", "type": "file"}, {"path": "CLAUDE.md", "type": "file"}, {"path": "notes/a.md", "type": "file"}]
    nodes = json.loads(json.dumps(backend.tree))               # rated as a key: a share holder is not shown hidden names
    files._project_tree(nodes, policy.KEY, files._command_locks(A, policy.KEY))
    parent, hidden, instructions, note = nodes
    assert parent["restricted"] == ["delete"] and parent["restricted_rule"] == "allowed_command_folder"
    assert parent["children"][0]["restricted_rule"] == "allowed_command_folder"
    assert parent["children"][0]["children"][0]["restricted_rule"] == "allowed_command_folder"
    assert hidden["restricted_rule"] == "allowed_command_hidden_path"
    assert "restricted_rule" not in instructions and "restricted_rule" not in note
    plain = json.loads(json.dumps(backend.tree))
    files._project_tree(plain, policy.KEY, {})                 # no list: no rule on any node
    assert all("restricted_rule" not in node for node in plain)
    # A file the table holds by itself keeps the table's reason, also inside a listed folder.
    secret = [{"path": "resources/search/.env", "type": "file"}]
    files._project_tree(secret, policy.KEY, files._command_locks(A, policy.KEY))
    assert secret[0]["restricted"] and "restricted_rule" not in secret[0]


@pytest.mark.parametrize("call, path", [(_write, "resources/search/run.sh"), (_mkdir, "resources/search/lib"),
                                        (_delete, "resources/search/run.sh"), (_write, ".curlrc")])
def test_the_owner_changes_them_as_before(backend, call, path):
    backend.tier = policy.OWNER
    assert call(path)["success"] is True


@pytest.mark.parametrize("call, path", [(_write, "notes/a.md"), (_mkdir, "resources/other"),
                                        (_delete, "notes/a.md"), (_write, ".tmp/scratch.txt")])
def test_everything_else_is_written_as_before(backend, call, path):
    assert call(path)["success"] is True


@pytest.mark.parametrize("cfg", [{}, {"allowed_commands": {"seq": 3, "entries": []}}, {"max_turns_chat": 50}])
def test_with_no_list_the_same_folders_are_ordinary(backend, cfg):
    backend.cfg = cfg
    assert _write("resources/search/run.sh")["success"] is True
    assert _write(".curlrc")["success"] is True


@pytest.mark.parametrize("call, action", [(_write, "file_write"), (_mkdir, "file_mkdir"), (_delete, "file_delete")])
@pytest.mark.parametrize("code, rule", [("allowed_command_folder", "allowed_command_folder"),
                                        ("allowed_command_hidden_path", "allowed_command_hidden_path"),
                                        ("hard_linked_file", "allowed_command_folder")])
def test_a_change_the_agent_server_refused_for_a_listed_command_is_audited(backend, call, action, code, rule):
    """Only the agent server sees where a link leads: its refusal is the same
    event as the backend's own, and leaves the same row."""
    backend.agent_answer = _Response({"detail": {"code": code, "message": "no"}}, status_code=403)
    detail = _refused(call, "work/link/run.sh")
    assert detail == {"code": code, "message": "no"}
    assert backend.audit == [(f"{action}_refused", "work/link/run.sh", 403, policy.SHARE,
                              {"code": code, "rule": rule})]


@pytest.mark.parametrize("answer", [
    _Response({"detail": "Access denied: not a regular file"}, status_code=403),
    _Response({"detail": {"code": "protected", "message": "no"}}, status_code=403),
    _Response({"detail": {"code": "allowed_command_folder"}}, status_code=404),
])
def test_the_agent_servers_other_refusals_are_not_named_as_this_one(backend, answer):
    backend.agent_answer = answer
    with pytest.raises(HTTPException):
        _write("notes/a.md")
    assert backend.audit == []


@pytest.mark.parametrize("tier", [policy.OWNER, policy.SHARE, policy.KEY])
def test_the_callers_tier_goes_to_the_agent_with_every_change(backend, tier):
    backend.tier = tier
    _write("notes/a.md")
    _mkdir("notes/new")
    _delete("notes/a.md")
    assert [(m, p, params["tier"]) for m, p, params in backend.calls] == [
        ("PUT", "/api/files", tier), ("POST", "/api/files/mkdir", tier), ("DELETE", "/api/files", tier)]


def test_the_files_tab_marks_what_the_caller_cannot_change(backend):
    tree = asyncio.run(files.list_agent_files_logic(A, "/home/developer", _USER, _REQ))["tree"]
    folder, note = tree
    assert folder["restricted"] == ["write", "delete"] and folder["restricted_rule"] == "allowed_command_folder"
    assert folder["children"][0]["restricted"] == ["write", "delete"]
    assert "restricted" not in note
    backend.tier = policy.OWNER
    tree = asyncio.run(files.list_agent_files_logic(A, "/home/developer", _USER, _REQ))["tree"]
    assert "restricted" not in tree[0]


@pytest.mark.parametrize("cfg", [dict(STORED), {}], ids=["with-a-list", "no-list"])
@pytest.mark.parametrize("tier", [policy.SHARE, policy.KEY])
@pytest.mark.parametrize("call, path", [(_write, SNAPSHOT), (_mkdir, ".claude/shell-snapshots/d"),
                                        (_delete, SNAPSHOT), (_delete, ".claude/shell-snapshots")])
def test_the_shell_snapshot_folder_is_owner_tier_on_these_routes(backend, cfg, tier, call, path):
    """A move is a write of the new name and a delete of the old one: both are refused."""
    backend.cfg, backend.tier = cfg, tier
    _refused(call, path)
    assert not backend.calls


# ---- the agent server: where links really lead ---------------------------------------------------

def _load_router():
    spec = importlib.util.spec_from_file_location("_test1637_agent_files", str(_ROUTER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def agent(tmp_path, monkeypatch):
    """A temporary home with an allowed script, an interpreter entry whose
    environment is reached through a link, and a link into the script's folder."""
    mod = _load_router()
    base = (tmp_path / "home").resolve()
    for rel in ("resources/search/run.sh", "runtime/python3.12", "tools/search.py", "notes/a.md"):
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text("old")
    (base / "venv/bin").mkdir(parents=True)
    (base / "venv/bin/python").symlink_to(base / "runtime/python3.12")
    (base / "work").mkdir()
    (base / "work/l").symlink_to(base / "resources/search")
    list_path = tmp_path / "command-allow-list.json"
    acl.write({"seq": 1, "entries": [PLAIN, INTERP]}, str(list_path))
    monkeypatch.setattr(mod, "_HOME", base)
    monkeypatch.setattr(mod, "_ALLOW_LIST_PATH", str(list_path))
    app = FastAPI()
    app.include_router(mod.router)
    return SimpleNamespace(mod=mod, base=base, client=TestClient(app), list_path=list_path)


def _put(agent, path, tier=None):
    params = {"path": path} if tier is None else {"path": path, "tier": tier}
    return agent.client.put("/api/files", params=params, json={"content": "new"})


def _is_lock_refusal(r):
    return r.status_code == 403 and r.json()["detail"]["code"] == "allowed_command_folder"


@pytest.mark.parametrize("tier", ["share", "key", "something-new"])
@pytest.mark.parametrize("path", ["resources/search/run.sh", "resources/search/new.py",
                                  "work/l/run.sh",                     # a link into the folder
                                  "runtime/sitecustomize.py",          # where the linked interpreter really is
                                  "venv/pyvenv.cfg", "tools/search.py",
                                  "package.json", "resources/package.json"])  # what Node reads above
def test_the_agent_server_refuses_a_write_into_a_locked_folder_below_the_owner(agent, tier, path):
    r = _put(agent, path, tier)
    assert _is_lock_refusal(r), r.text
    assert r.json()["detail"]["message"] == ("A command the owner allows for everyone depends on this, so only "
                                             "the owner or an admin changes it.")
    assert (agent.base / "resources/search/run.sh").read_text() == "old"


@pytest.mark.parametrize("tier", ["share", "key", "something-new"])
def test_the_agent_server_gives_a_hidden_file_its_own_sentence(agent, tier):
    hidden = {"code": "allowed_command_hidden_path",
              "message": ("While the owner allows commands for everyone, only the owner or an admin changes "
                          "hidden files at the top of the agent's home.")}
    r = _put(agent, ".curlrc", tier)
    assert r.status_code == 403 and r.json()["detail"] == hidden, r.text
    assert not (agent.base / ".curlrc").exists()
    r = agent.client.post("/api/files/mkdir", params={"path": ".cache/uv", "tier": tier})
    assert r.status_code == 403 and r.json()["detail"] == hidden, r.text


@pytest.mark.parametrize("tier", [None, "owner"])
def test_the_owner_and_the_platforms_own_writers_are_not_held(agent, tier):
    assert _put(agent, "resources/search/run.sh", tier).status_code == 200
    assert (agent.base / "resources/search/run.sh").read_text() == "new"


def test_mkdir_and_delete_are_held_the_same_way(agent):
    client = agent.client
    assert _is_lock_refusal(client.post("/api/files/mkdir", params={"path": "work/l/lib", "tier": "share"}))
    assert _is_lock_refusal(client.delete("/api/files", params={"path": "work/l/run.sh", "tier": "key"}))
    assert _is_lock_refusal(client.delete("/api/files", params={"path": "resources", "tier": "share"}))
    assert (agent.base / "resources/search/run.sh").exists() and not (agent.base / "resources/search/lib").exists()
    assert client.post("/api/files/mkdir", params={"path": "notes/sub", "tier": "share"}).status_code == 200
    assert client.delete("/api/files", params={"path": "notes/a.md", "tier": "share"}).status_code == 200


def test_an_ordinary_write_passes_at_every_tier(agent):
    for tier in ("share", "key"):
        assert _put(agent, "notes/b.md", tier).status_code == 200
        assert _put(agent, ".tmp/scratch.txt", tier).status_code == 200


def test_a_file_with_a_second_name_is_not_written_below_the_owner(agent):
    os.link(agent.base / "resources/search/run.sh", agent.base / "notes/copy.sh")
    r = _put(agent, "notes/copy.sh", "share")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "hard_linked_file"
    assert (agent.base / "resources/search/run.sh").read_text() == "old"
    assert _put(agent, "notes/copy.sh", "owner").status_code == 200


@pytest.mark.parametrize("content", [None, "{not json", json.dumps({"seq": 2, "entries": []})])
def test_with_no_list_the_agent_server_holds_nothing(agent, content):
    os.chmod(agent.list_path, 0o644)
    if content is None:
        agent.list_path.unlink()
    else:
        agent.list_path.write_text(content)
    assert _put(agent, "resources/search/run.sh", "share").status_code == 200
    assert _put(agent, ".curlrc", "key").status_code == 200


def test_the_agent_server_reads_the_file_the_backend_writes():
    assert _load_router()._ALLOW_LIST_PATH == acl.LIST_PATH
