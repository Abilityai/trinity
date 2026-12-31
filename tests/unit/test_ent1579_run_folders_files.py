"""The Files routes keep the folders an agent runs ops from at owner tier
(trinity-enterprise#1579).

A share covers an agent's files except credentials, runtime config, its
instructions and the files it runs. The last part is decided inside the
container, from the agent's own text and its template's `runs:` list
(`command_allow_list.run_dirs`), so two places hold it:

* the agent server refuses a share- or key-tier write, mkdir or delete in a
  run folder, by the path as named and as resolved, refuses a write to a file
  that has a second name while run folders exist, and lists the folders;
* the backend marks those nodes in the Files tab from the list's answer,
  records the agent server's refusal, and lets a share holder write only to an
  agent whose image applies the rule.

Related flow: docs/memory/feature-flows/file-browser.md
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

from services import file_path_policy as policy
from services.agent_service import files

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_ROUTER = _REPO / "docker/base-image/agent_server/routers/files.py"
A = "agent-a"
SKILL = "---\nname: report\n---\n1. Run `python3 ops/report.py list` and read the table.\n"


# ---- the agent server: the rule itself ---------------------------------------------------------------

def _load_router():
    spec = importlib.util.spec_from_file_location("_test1579_agent_files", str(_ROUTER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def agent(tmp_path, monkeypatch):
    """A temporary home whose one skill runs `ops/report.py`, a notes
    folder, a link from the notes into the ops, and no allowed commands."""
    mod = _load_router()
    base = (tmp_path / "home").resolve()
    for rel, text in ((".claude/skills/report/SKILL.md", SKILL), ("ops/report.py", "old"),
                      ("notes/a.md", "old"), ("sites/a/package.json", "{}"), ("uploads/brief.txt", "old")):
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text(text)
    (base / "notes/l").symlink_to(base / "ops")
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


def _is_run_refusal(r):
    return r.status_code == 403 and r.json()["detail"]["code"] == "run_folder"


@pytest.mark.parametrize("tier", ["share", "key", "something-new"])
@pytest.mark.parametrize("path", ["ops/report.py",        # the script the skill names
                                  "ops/helper.py",          # a new file beside it
                                  "ops/lib/util.py",
                                  "notes/l/report.py",        # a link into the folder
                                  "package.json", "bin/tool"])  # what the script's start reads beside it
def test_a_write_into_a_run_folder_is_refused_below_the_owner(agent, tier, path):
    r = _put(agent, path, tier)
    assert _is_run_refusal(r), r.text
    assert (agent.base / "ops/report.py").read_text() == "old"
    assert not (agent.base / "ops/helper.py").exists()


def test_the_refusal_is_the_share_sentence(agent):
    assert _put(agent, "ops/report.py", "share").json()["detail"] == {
        "code": "run_folder", "message": files._SHARE_TIER_MESSAGE}
    assert files._SHARE_TIER_MESSAGE.endswith("except credentials, runtime config, its instructions, its scripts folder and the other files it runs.")


@pytest.mark.parametrize("tier", ["share", "key"])
def test_mkdir_and_delete_are_held_the_same_way(agent, tier):
    assert _is_run_refusal(_mkdir(agent, "ops/x", tier))
    assert _is_run_refusal(_mkdir(agent, "notes/l/x", tier))
    assert _is_run_refusal(_delete(agent, "ops/report.py", tier))
    assert _is_run_refusal(_delete(agent, "ops", tier))
    assert (agent.base / "ops/report.py").exists() and not (agent.base / "ops/x").exists()


@pytest.mark.parametrize("tier", [None, "owner"])
def test_the_owner_and_the_platforms_own_writers_are_not_held(agent, tier):
    assert _put(agent, "ops/report.py", tier).status_code == 200
    assert (agent.base / "ops/report.py").read_text() == "new"


@pytest.mark.parametrize("tier", ["share", "key"])
def test_every_other_file_is_changed_as_before(agent, tier):
    assert _put(agent, "notes/a.md", tier).status_code == 200
    assert _put(agent, "sites/a/data.json", tier).status_code == 200
    assert _mkdir(agent, "notes/sub", tier).status_code == 200
    assert _delete(agent, "notes/a.md", tier).status_code == 200


def test_with_no_script_named_the_same_folder_is_ordinary(agent):
    (agent.base / ".claude/skills/report/SKILL.md").write_text("Read the notes and answer.\n")
    assert _put(agent, "ops/report.py", "share").status_code == 200
    assert _put(agent, "data.json", "key").status_code == 200


@pytest.mark.parametrize("tier", ["share", "key"])
def test_a_folder_the_template_declares_is_held(agent, tier):
    (agent.base / "template.yaml").write_text("name: a\nruns:\n  - sites/\n")
    assert _is_run_refusal(_put(agent, "sites/a/package.json", tier))
    assert _is_run_refusal(_put(agent, "sites/a/app/page.tsx", tier))
    assert _is_run_refusal(_delete(agent, "sites", tier))
    assert (agent.base / "sites/a/package.json").read_text() == "{}"
    assert _put(agent, "notes/a.md", tier).status_code == 200


@pytest.mark.parametrize("tier", ["share", "key"])
def test_a_template_that_declares_run_folders_is_itself_held(agent, tier):
    """The declaration is the owner's: below the owner tier the template that
    lists folders under `runs:` is not changed or deleted, an instructions
    grant included (the backend asks for that grant before this)."""
    (agent.base / "template.yaml").write_text("name: a\nruns:\n  - sites/\n")
    assert _is_run_refusal(_put(agent, "template.yaml", tier))
    assert _is_run_refusal(_delete(agent, "template.yaml", tier))
    assert (agent.base / "template.yaml").read_text() == "name: a\nruns:\n  - sites/\n"
    assert _put(agent, "template.yaml", "owner").status_code == 200


@pytest.mark.parametrize("text", ["name: a\n", "name: a\nruns: []\n"])
def test_a_template_that_declares_nothing_stays_a_keys_to_change(agent, text):
    (agent.base / "template.yaml").write_text(text)
    assert _put(agent, "template.yaml", "key").status_code == 200


@pytest.mark.parametrize("tier", ["share", "key"])
@pytest.mark.parametrize("nested", ["docs/.claude/rules/style.md", "docs/a/b/.claude/commands/run.md"])
def test_a_folder_that_holds_a_nested_dot_claude_is_not_deleted_below_the_owner(agent, tier, nested):
    """A `.claude` folder at any depth is owner tier to delete; so is a folder
    above one, whatever else the agent holds."""
    (agent.base / ".claude/skills/report/SKILL.md").write_text("Read the notes and answer.\n")
    (agent.base / nested).parent.mkdir(parents=True)
    (agent.base / nested).write_text("old")
    (agent.base / "docs/readme.md").write_text("old")
    r = _delete(agent, "docs", tier)
    assert r.status_code == 403, r.text
    assert (agent.base / nested).read_text() == "old"
    assert _delete(agent, "docs/readme.md", tier).status_code == 200
    assert _delete(agent, "docs", "owner").status_code == 200


@pytest.mark.parametrize("tier", ["share", "key"])
def test_a_folder_with_no_nested_dot_claude_is_deleted_as_before(agent, tier):
    (agent.base / ".claude/skills/report/SKILL.md").write_text("Read the notes and answer.\n")
    (agent.base / "docs/claude/rules").mkdir(parents=True)
    (agent.base / "docs/claude/rules/style.md").write_text("old")
    assert _delete(agent, "docs", tier).status_code == 200


def test_a_file_with_a_second_name_is_not_written_below_the_owner(agent):
    """A second name for a script would be written outside its folder."""
    os.link(agent.base / "ops/report.py", agent.base / "notes/copy.py")
    r = _put(agent, "notes/copy.py", "share")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "hard_linked_file", r.text
    assert (agent.base / "ops/report.py").read_text() == "old"
    assert _put(agent, "notes/copy.py", "owner").status_code == 200


@pytest.mark.parametrize("tier", ["share", "key"])
def test_a_declaration_that_cannot_be_read_holds_every_file_and_says_why(agent, tier):
    (agent.base / "template.yaml").write_text("runs: ops/ and more\n")
    r = _put(agent, "notes/a.md", tier)
    assert _is_run_refusal(r)
    detail = r.json()["detail"]
    assert detail["cause"] == "declaration"
    assert detail["message"] == files._SHARE_TIER_MESSAGE + " " + agent.mod._allow_list.run_cause_text("declaration")
    assert _is_run_refusal(_mkdir(agent, "new-folder", tier))
    assert _is_run_refusal(_delete(agent, "notes/a.md", tier))
    assert _is_run_refusal(_put(agent, "uploads/brief.txt", tier))
    assert _is_run_refusal(_put(agent, ".tmp/scratch.txt", tier))
    assert (agent.base / "notes/a.md").read_text() == "old"
    assert _put(agent, "notes/a.md", "owner").status_code == 200


def test_a_scan_that_fails_holds_every_file(agent, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(agent.mod._allow_list, "run_scan", broken)
    r = _put(agent, "notes/a.md", "share")
    assert _is_run_refusal(r) and r.json()["detail"]["cause"] == "unreadable"
    assert _is_run_refusal(_put(agent, "uploads/brief.txt", "share"))
    assert _put(agent, "notes/a.md", "owner").status_code == 200


@pytest.mark.parametrize("tier", ["share", "key"])
def test_a_script_in_the_home_leaves_uploads_and_the_temp_folder(agent, tier):
    (agent.base / ".claude/skills/report/SKILL.md").write_text("Run `python3 main.py`.\n")
    for rel in ("main.py", "helper.py", "pkgs/bin/activate"):
        (agent.base / rel).parent.mkdir(parents=True, exist_ok=True)
        (agent.base / rel).write_text("old")
    for rel in ("main.py", "helper.py", "pkgs/bin/activate", "pkgs/lib/new.py", "notes/a.md"):
        r = _put(agent, rel, tier)
        assert _is_run_refusal(r) and r.json()["detail"]["cause"] == "home_script", rel
    assert (agent.base / "helper.py").read_text() == "old"
    assert _put(agent, "uploads/brief.txt", tier).status_code == 200
    assert _put(agent, ".tmp/scratch.txt", tier).status_code == 200


def test_a_refusal_in_a_named_run_folder_gives_no_cause(agent):
    assert "cause" not in _put(agent, "ops/report.py", "share").json()["detail"]


def test_a_run_folder_that_is_a_link_holds_the_folder_it_leads_to(agent):
    """The agent server holds the folders as named and as the files really lie."""
    (agent.base / "real/tools").mkdir(parents=True)
    (agent.base / "real/tools/run.py").write_text("old")
    (agent.base / "tools").symlink_to(agent.base / "real/tools")
    (agent.base / ".claude/skills/report/SKILL.md").write_text("Run `python3 tools/run.py`.\n")
    assert _is_run_refusal(_put(agent, "real/tools/run.py", "share"))
    assert _is_run_refusal(_put(agent, "real/tools/helper.py", "share"))
    assert (agent.base / "real/tools/run.py").read_text() == "old"


@pytest.mark.parametrize("how", ["declared", "named"])
def test_a_link_on_the_way_to_a_run_folder_is_held_itself(agent, how):
    """Whoever replaces a link in the middle chooses the folder the script runs from."""
    (agent.base / "a/real").mkdir(parents=True)
    (agent.base / "a/real/run.py").write_text("old")
    (agent.base / "a/cur").symlink_to("real")
    if how == "declared":
        (agent.base / "template.yaml").write_text("runs: [a/cur]\n")
        (agent.base / ".claude/skills/report/SKILL.md").write_text("Nothing to run.\n")
    else:
        (agent.base / ".claude/skills/report/SKILL.md").write_text("Run `python3 a/cur/run.py`.\n")
    assert _is_run_refusal(_delete(agent, "a/cur", "share"))
    assert (agent.base / "a/cur").is_symlink()
    assert _is_run_refusal(_put(agent, "a/real/run.py", "share"))


def test_a_path_named_through_a_link_out_of_a_run_folder_is_refused_as_named(agent):
    (agent.base / "ops/out").symlink_to(agent.base / "notes")
    assert _is_run_refusal(_put(agent, "ops/out/a.md", "share"))
    assert (agent.base / "notes/a.md").read_text() == "old"


def test_a_second_name_refused_on_this_rules_account_says_so(agent):
    os.link(agent.base / "ops/report.py", agent.base / "notes/copy.py")
    detail = _put(agent, "notes/copy.py", "share").json()["detail"]
    assert detail["code"] == "hard_linked_file" and detail["rule"] == "run_folder"


def test_the_list_names_the_run_folders_and_why_the_home_is_held(agent):
    (agent.base / "template.yaml").write_text("runs: [sites]\n")
    base = str(agent.base)
    body = agent.client.get("/api/files", params={"path": base}).json()
    assert {f"{base}/ops", f"{base}/sites", f"{base}/package.json", f"{base}/bin"} <= set(body["run_folders"])
    assert body["run_hold"] is None
    (agent.base / "template.yaml").write_text("runs: {}\n")
    body = agent.client.get("/api/files", params={"path": base}).json()
    assert set(body["run_folders"]) == {base, f"{base}/uploads", f"{base}/.tmp"}
    assert body["run_hold"] == "declaration"


# ---- the backend: the marks, the audit row, the image --------------------------------------------------

class _Response:
    def __init__(self, body, status_code=200):
        self._body, self.status_code, self.text = body, status_code, json.dumps(body)

    def json(self):
        return self._body


_TREE = [{"path": "ops", "type": "directory", "children": [{"path": "ops/report.py", "type": "file"}]},
         {"path": "work", "type": "directory", "children": [
             {"path": "work/jobs", "type": "directory", "children": []}, {"path": "work/a.md", "type": "file"}]},
         {"path": "notes/a.md", "type": "file"}, {"path": "uploads", "type": "directory", "children": []},
         {"path": "CLAUDE.md", "type": "file"}]
_RUNS = [f"{policy.HOME}/ops", f"{policy.HOME}/work/jobs"]


@pytest.fixture
def backend(monkeypatch):
    """`files` with one agent, no allowed commands, and the agent server recorded."""
    state = SimpleNamespace(calls=[], audit=[], probes=[], tier=policy.SHARE, runs=list(_RUNS), hold=None,
                            agent_answer=None,
                            tokens={"_open_for_read", "_walk_dir_nofollow", files._RUN_FOLDER_PROBE_PATTERN})
    db = SimpleNamespace(can_user_access_agent=lambda u, a: True,
                         get_guardrails_config=lambda a, strict=False: {})
    monkeypatch.setattr(files, "db", db)
    monkeypatch.setattr(files, "agent_may_reach", lambda *a, **k: True)
    monkeypatch.setattr(files, "_may_reach_for_path", lambda *a, **k: True)
    monkeypatch.setattr(files, "_caller_tier", lambda user, agent: state.tier)
    monkeypatch.setattr(files, "get_agent_container", lambda name: SimpleNamespace(
        status="running", id="c-1579", attrs={"Image": "sha256:img-1579"}))

    async def nothing(*a, **k):
        return None

    async def audit(action, request, user, agent, path, status, tier, **extra):
        state.audit.append((action, path, status, tier, extra))

    async def agent(agent_name, method, path, **kwargs):
        state.calls.append((method, path, kwargs.get("params")))
        if state.agent_answer is not None:
            return state.agent_answer
        body = {"success": True, "tree": json.loads(json.dumps(_TREE))}
        if state.runs is not None:
            body["run_folders"] = state.runs
            body["run_hold"] = state.hold
        return _Response(body)

    async def probe(container, command, timeout=None):
        # `grep -qs<F|E> -- <token> <file>`: 0 when the image's router carries it.
        state.probes.append(command)
        return {"exit_code": 0 if command[3] in state.tokens else 1, "output": "", "timed_out": False}

    monkeypatch.setattr(files, "container_reload", nothing)
    monkeypatch.setattr(files, "_require_skill_capability", nothing)
    monkeypatch.setattr(files, "_audit_mutation", audit)
    monkeypatch.setattr(files, "agent_http_request", agent)
    monkeypatch.setattr(files, "execute_command_in_container", probe)
    for cache in ("_READ_POLICY_PROBE_CACHE", "_WRITE_POLICY_PROBE_CACHE", "_RUN_FOLDER_PROBE_CACHE"):
        monkeypatch.setattr(files, cache, {}, raising=False)
    return state


_USER = SimpleNamespace(username="mate", id=9)
_REQ = SimpleNamespace(method="PUT", scope={"path": "/api/agents/agent-a/files"}, client=None, state=SimpleNamespace())


def _listed():
    tree = asyncio.run(files.list_agent_files_logic(A, "/home/developer", _USER, _REQ))["tree"]
    return {node["path"]: node for node in tree}


def _write(path):
    return asyncio.run(files.update_agent_file_logic(A, path, "x", _USER, _REQ))


def _mk(path):
    return asyncio.run(files.create_agent_folder_logic(A, path, _USER, _REQ))


def _rm(path):
    return asyncio.run(files.delete_agent_file_logic(A, path, _USER, _REQ))


@pytest.mark.parametrize("tier", [policy.SHARE, policy.KEY])
def test_the_files_tab_marks_what_the_caller_cannot_change(backend, tier):
    backend.tier = tier
    nodes = _listed()
    assert nodes["ops"]["restricted"] == ["write", "delete"]
    assert nodes["ops"]["children"][0]["restricted"] == ["write", "delete"]
    assert nodes["work"]["restricted"] == ["delete"]                 # it holds a run folder
    assert nodes["work"]["children"][0]["restricted"] == ["write", "delete"]
    assert "restricted" not in nodes["work"]["children"][1]
    assert "restricted" not in nodes["notes/a.md"] and "restricted" not in nodes["uploads"]
    # The table's own reason is the one shown: no allowed-command wording.
    assert all("restricted_rule" not in node for node in (nodes["ops"], nodes["work"]))


def test_the_owner_sees_no_marks(backend):
    backend.tier = policy.OWNER
    nodes = _listed()
    assert all("restricted" not in nodes[path] for path in ("ops", "work", "notes/a.md"))
    assert "restricted" not in nodes["ops"]["children"][0]


def test_an_agent_that_names_no_run_folders_marks_nothing_more(backend):
    backend.runs = []
    nodes = _listed()
    assert "restricted" not in nodes["ops"] and nodes["CLAUDE.md"]["restricted"] == ["write", "delete"]


@pytest.mark.parametrize("answer", ["ops", [1, None], ["relative/path"], ["x"] * 5000])
def test_an_answer_the_backend_cannot_use_marks_every_file(backend, answer):
    """The same direction as the agent server's own: nothing is shown as open on a guess."""
    backend.runs = answer
    nodes = _listed()
    assert nodes["notes/a.md"]["restricted"] == ["write", "delete"]
    assert nodes["ops"]["restricted"] == ["write", "delete"]
    assert nodes["uploads"]["restricted"] == ["write", "delete"]


@pytest.mark.parametrize("call, action", [(_write, "file_write"), (_mk, "file_mkdir"), (_rm, "file_delete")])
def test_the_agent_servers_refusal_is_audited_as_this_rule(backend, call, action):
    backend.agent_answer = _Response({"detail": {"code": "run_folder", "message": "no"}}, status_code=403)
    with pytest.raises(HTTPException) as exc:
        call("ops/report.py")
    assert exc.value.status_code == 403 and exc.value.detail == {"code": "run_folder", "message": "no"}
    assert backend.audit == [(f"{action}_refused", "ops/report.py", 403, policy.SHARE,
                              {"code": "run_folder", "rule": "run_folder"})]


@pytest.mark.parametrize("call", [_write, _mk, _rm])
def test_a_share_holder_writes_only_to_an_image_that_applies_the_rule(backend, call):
    backend.tokens = {"_open_for_read", "_walk_dir_nofollow"}          # an image from before this rule
    with pytest.raises(HTTPException) as exc:
        call("notes/a.md")
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "agent_restart_required"
    assert not backend.calls                                           # the agent was never asked
    backend.tokens.add(files._RUN_FOLDER_PROBE_PATTERN)                # restarted on the current image
    files._RUN_FOLDER_PROBE_CACHE.clear()
    assert call("notes/a.md")["success"] is True


@pytest.mark.parametrize("call", [_write, _mk, _rm])
def test_a_key_does_not_change_files_on_an_image_from_before_this_rule(backend, call):
    """For people and for keys: an older image holds no run folder for either."""
    backend.tier = policy.KEY
    backend.tokens = {"_open_for_read", "_walk_dir_nofollow"}
    with pytest.raises(HTTPException) as exc:
        call("notes/a.md")
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "agent_restart_required"
    assert not backend.calls


@pytest.mark.parametrize("tier", [policy.SHARE, policy.KEY])
def test_an_image_from_before_the_build_file_holds_waits_for_the_restart(backend, tier):
    """trinity-enterprise#1967 reuses this marker: an image that applies the
    run-folder rule but not the build and test file holds answers no."""
    backend.tier = tier
    backend.tokens = {"_open_for_read", "_walk_dir_nofollow",
                      r"^    _refuse_run_folder\(named, target, verb, tier\)$"}
    with pytest.raises(HTTPException) as exc:
        _write("notes/a.md")
    assert exc.value.detail["code"] == "agent_restart_required" and not backend.calls


def test_a_key_still_passes_the_older_link_check_and_its_row_says_so(backend):
    """What stood before this rule: an image that has it but not the link check
    lets a key through with a marked row."""
    backend.tier = policy.KEY
    backend.tokens = {"_open_for_read", files._RUN_FOLDER_PROBE_PATTERN}
    assert _write("notes/a.md")["success"] is True
    assert backend.audit[-1] == ("file_write", "notes/a.md", 200, policy.KEY, {"unverified_image": True})


def test_the_owner_writes_to_an_older_image(backend):
    backend.tier = policy.OWNER
    backend.tokens = set()
    assert _write("ops/report.py")["success"] is True


def _grep(pattern, text, tmp_path):
    """The probe as the backend runs it, over `text` in place of the image's router."""
    import subprocess
    target = tmp_path / "files.py"
    target.write_text(text)
    return subprocess.run(["grep", "-qsE", "--", pattern, str(target)]).returncode


def test_the_image_probe_asks_for_the_rule_as_code(backend, tmp_path):
    """The backend greps the agent server's source. It asks for the line that
    applies the rule, whole, so a mention of the name does not answer for it."""
    _write("notes/a.md")
    asked = [cmd for cmd in backend.probes if cmd[3] == files._RUN_FOLDER_PROBE_PATTERN]
    assert asked and asked[0][:3] == ["grep", "-qsE", "--"]
    src = _ROUTER.read_text()
    pattern = files._RUN_FOLDER_PROBE_PATTERN
    assert _grep(pattern, src, tmp_path) == 0                                       # the shipped router
    # The marker is the line after the run-folder rule (trinity-enterprise#1967
    # reuses it): an image that carries it applies both.
    run = "    _refuse_run_folder(named, target, verb, tier)\n"
    call = "    _refuse_tool_loaded(target, verb, tier)\n"
    assert src.count(run) == 1 and src.count(call) == 1 and src.index(run) < src.index(call)
    assert _grep(pattern, src.replace(call, ""), tmp_path) == 1                     # the rule not applied
    assert _grep(pattern, src.replace(call, "    # _refuse_tool_loaded(target, verb, tier)\n"), tmp_path) == 1
    assert _grep(pattern, "# _refuse_tool_loaded(target, verb, tier)\n"
                          'NOTE = "_refuse_tool_loaded"\n', tmp_path) == 1


@pytest.mark.parametrize("tier", [policy.SHARE, policy.KEY, policy.OWNER])
def test_the_tier_the_backend_decided_is_what_the_agent_server_is_told(backend, tier):
    """The agent server holds a run folder only for a tier it is told of."""
    backend.tier = tier
    for call, method in ((_write, "PUT"), (_mk, "POST"), (_rm, "DELETE")):
        backend.calls.clear()
        call("notes/a.md")
        sent = [params for verb, _, params in backend.calls if verb == method]
        assert sent and sent[-1]["tier"] == tier, (method, sent)


def test_the_list_says_why_the_home_is_held_to_every_tier(backend):
    import services.command_allow_list as acl
    backend.runs, backend.hold = [policy.HOME, f"{policy.HOME}/uploads", f"{policy.HOME}/.tmp"], "declaration"
    for tier in (policy.SHARE, policy.OWNER):
        backend.tier = tier
        data = asyncio.run(files.list_agent_files_logic(A, "/home/developer", _USER, _REQ))
        assert data["run_hold"] == {"cause": "declaration", "message": acl.run_cause_text("declaration")}
        assert "run_folders" not in data
    backend.tier = policy.SHARE
    assert _listed()["uploads"]["restricted"] == ["write", "delete"]
    backend.hold = None
    assert asyncio.run(files.list_agent_files_logic(A, "/home/developer", _USER, _REQ))["run_hold"] is None
    backend.hold = {"not": "a cause"}
    data = asyncio.run(files.list_agent_files_logic(A, "/home/developer", _USER, _REQ))
    assert data["run_hold"]["cause"] == "unreadable"


@pytest.mark.parametrize("detail, extra", [
    ({"code": "run_folder", "message": "no", "cause": "declaration"},
     {"code": "run_folder", "rule": "run_folder", "cause": "declaration"}),
    ({"code": "hard_linked_file", "rule": "run_folder", "message": "no"},
     {"code": "hard_linked_file", "rule": "run_folder"}),
    ({"code": "hard_linked_file", "message": "no"},
     {"code": "hard_linked_file", "rule": "allowed_command_folder"}),
    ({"code": "run_folder", "message": "no", "cause": "<script>"},
     {"code": "run_folder", "rule": "run_folder", "cause": "unreadable"}),
])
def test_the_audit_row_names_the_rule_that_refused_and_why(backend, detail, extra):
    backend.agent_answer = _Response({"detail": detail}, status_code=403)
    with pytest.raises(HTTPException):
        _write("notes/a.md")
    assert backend.audit == [("file_write_refused", "notes/a.md", 403, policy.SHARE, extra)]


# ---- both halves together: the backend's routes over the real agent server ---------------------------

@pytest.fixture
def chain(agent, monkeypatch):
    """The backend's file routes with the agent server above in place of the
    container: the tier it decides, the image probe as a real `grep` over the
    shipped router, the refusal and its audit row."""
    import json as json_module
    import subprocess
    state = SimpleNamespace(audit=[], tier=policy.SHARE, agent=agent)
    monkeypatch.setattr(files, "db", SimpleNamespace(can_user_access_agent=lambda u, a: True,
                                                     get_guardrails_config=lambda a, strict=False: {}))
    monkeypatch.setattr(files, "agent_may_reach", lambda *a, **k: True)
    monkeypatch.setattr(files, "_may_reach_for_path", lambda *a, **k: True)
    monkeypatch.setattr(files, "_caller_tier", lambda user, name: state.tier)
    monkeypatch.setattr(files, "get_agent_container", lambda name: SimpleNamespace(
        status="running", id="c-chain", attrs={"Image": "sha256:img-chain"}))

    async def nothing(*a, **k):
        return None

    async def audit(action, request, user, name, path, status, tier, **extra):
        state.audit.append((action, path, status, tier, extra))

    async def grep(container, command, timeout=None):
        done = subprocess.run(command[:-1] + [str(_ROUTER)], capture_output=True, text=True)
        return {"exit_code": done.returncode, "output": done.stdout + done.stderr, "timed_out": False}

    async def to_agent(name, method, path, params=None, json=None, **kwargs):
        sent = dict(params or {})
        sent["path"] = sent["path"].replace(policy.HOME, str(agent.base))
        answer = agent.client.request(method, path, params=sent, json=json)
        text = answer.text.replace(str(agent.base), policy.HOME)     # the container's own paths
        return _Response(json_module.loads(text), answer.status_code)

    for name, value in (("container_reload", nothing), ("_require_skill_capability", nothing),
                        ("_audit_mutation", audit), ("agent_http_request", to_agent),
                        ("execute_command_in_container", grep)):
        monkeypatch.setattr(files, name, value)
    for cache in ("_READ_POLICY_PROBE_CACHE", "_WRITE_POLICY_PROBE_CACHE", "_RUN_FOLDER_PROBE_CACHE"):
        monkeypatch.setattr(files, cache, {}, raising=False)
    return state


@pytest.mark.parametrize("tier", [policy.SHARE, policy.KEY, policy.OWNER])
@pytest.mark.parametrize("path", ["ops/report.py", "ops/helper.py", "notes/a.md"])
def test_a_write_through_the_backend_ends_where_the_rule_says(chain, tier, path):
    chain.tier = tier
    target = chain.agent.base / path
    try:
        asyncio.run(files.update_agent_file_logic(A, path, "changed", _USER, _REQ))
        outcome = 200
    except HTTPException as refused:
        outcome = (refused.status_code, refused.detail["code"])
    changed = target.exists() and target.read_text() == "changed"
    if tier != policy.OWNER and path.startswith("ops/"):
        assert outcome == (403, "run_folder") and not changed
        assert chain.audit[-1] == ("file_write_refused", path, 403, tier, {"code": "run_folder", "rule": "run_folder"})
    else:
        assert outcome == 200 and changed


def test_a_fail_closed_state_reaches_the_person_refused_and_the_audit_row(chain):
    (chain.agent.base / "template.yaml").write_text("runs: ops/ and more\n")
    with pytest.raises(HTTPException) as refused:
        asyncio.run(files.update_agent_file_logic(A, "notes/a.md", "changed", _USER, _REQ))
    detail = refused.value.detail
    assert detail["code"] == "run_folder" and detail["cause"] == "declaration"
    assert "`runs:` list" in detail["message"]
    assert chain.audit[-1][-1] == {"code": "run_folder", "rule": "run_folder", "cause": "declaration"}
    data = asyncio.run(files.list_agent_files_logic(A, policy.HOME, _USER, _REQ))
    assert data["run_hold"]["cause"] == "declaration" and "run_folders" not in data
