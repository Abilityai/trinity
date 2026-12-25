"""The Files routes do not open what the owner keeps for themselves
(trinity-enterprise#1636).

The backend decides on the path as named, for every caller below the owner,
and hands the list to the agent server, which decides on the path as resolved.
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

from services import denied_access as rules
from services import file_path_policy as policy
from services.agent_service import files

pytestmark = pytest.mark.unit

_ROUTER = Path(__file__).resolve().parents[2] / "docker/base-image/agent_server/routers/files.py"
A = "agent-a"
PATHS = ["ledger", "notes/plan.txt"]


class _Response:
    def __init__(self, body, status_code=200):
        self._body, self.status_code, self.text = body, status_code, json.dumps(body)
        self.headers, self.content = {}, b"x"

    def json(self):
        return self._body


def _tree():
    return [{"path": "ledger", "type": "directory", "file_count": 2, "children": [
                {"path": "ledger/a.txt", "type": "file"}, {"path": "ledger/b.txt", "type": "file"}]},
            {"path": "notes", "type": "directory", "file_count": 2, "children": [
                {"path": "notes/plan.txt", "type": "file"}, {"path": "notes/other.txt", "type": "file"}]},
            {"path": "ledger-old.txt", "type": "file"}]


@pytest.fixture
def backend(monkeypatch):
    state = SimpleNamespace(cfg={"denied_access": {"seq": 1, "paths": PATHS, "tools": []}}, calls=[], audit=[],
                            tier=policy.SHARE, answer=None)

    def config(agent, strict=False):
        if strict and isinstance(state.cfg, Exception):
            raise state.cfg
        return None if isinstance(state.cfg, Exception) else state.cfg
    monkeypatch.setattr(files, "db", SimpleNamespace(can_user_access_agent=lambda u, a: True,
                                                     get_guardrails_config=config))
    monkeypatch.setattr(files, "agent_may_reach", lambda *a, **k: True)
    monkeypatch.setattr(files, "_may_reach_for_path", lambda *a, **k: True)
    monkeypatch.setattr(files, "_caller_tier", lambda user, agent: state.tier)
    monkeypatch.setattr(files, "_passes_owner_tier", lambda user, agent: state.tier == policy.OWNER)
    monkeypatch.setattr(files, "get_agent_container", lambda name: SimpleNamespace(status="running"))

    async def nothing(*a, **k):
        return None

    async def audit(action, request, user, agent, path, status, tier, **extra):
        state.audit.append((action, path, status, extra))

    async def agent(agent_name, method, path, **kwargs):
        state.calls.append((method, path, kwargs.get("headers")))
        return state.answer or _Response({"success": True, "tree": _tree(), "total_files": 5})
    for name in ("container_reload", "_require_skill_capability", "_refuse_below_owner_on_unverified_image",
                 "_enforce_owner_tier_read"):
        monkeypatch.setattr(files, name, nothing)
    monkeypatch.setattr(files, "_refuse_share_write_on_unverified_image", lambda *a, **k: asyncio.sleep(0, True))
    monkeypatch.setattr(files, "_audit_mutation", audit)
    monkeypatch.setattr(files, "agent_http_request", agent)
    return state


_USER = SimpleNamespace(username="mate", id=9)
_REQ = SimpleNamespace(method="GET", scope={"path": "/api/agents/agent-a/files"}, client=None, state=SimpleNamespace())
DOORS = {
    "list": lambda p: files.list_agent_files_logic(A, p, _USER, _REQ),
    "download": lambda p: files.download_agent_file_logic(A, p, _USER, _REQ),
    "preview": lambda p: files.preview_agent_file_logic(A, p, _USER, _REQ),
    "write": lambda p: files.update_agent_file_logic(A, p, "x", _USER, _REQ),
    "mkdir": lambda p: files.create_agent_folder_logic(A, p, _USER, _REQ),
    "delete": lambda p: files.delete_agent_file_logic(A, p, _USER, _REQ),
}


def _refused(door, path):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(DOORS[door](path))
    assert exc.value.status_code == 403
    return exc.value.detail


@pytest.mark.parametrize("tier", [policy.SHARE, policy.KEY])
@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("path", ["ledger", "ledger/a.txt", "/home/developer/ledger/not-there",
                                  "notes/../ledger/a.txt", "notes/plan.txt"])
def test_below_the_owner_every_door_is_closed_and_audited(backend, tier, door, path):
    backend.tier = tier
    detail = _refused(door, path)
    assert detail["code"] == "denied_access" and "owner" in detail["message"]
    assert backend.calls == []
    action, _path, status, extra = backend.audit[-1]
    assert action.endswith("_refused") and status == 403 and extra["rule"] == "denied_access"


def test_a_folder_that_holds_a_listed_path_is_not_deleted(backend):
    assert _refused("delete", "notes")["code"] == "denied_access"


@pytest.mark.parametrize("door", DOORS)
def test_the_owner_is_not_held(backend, door):
    backend.tier = policy.OWNER
    asyncio.run(DOORS[door]("ledger/a.txt"))
    assert not (backend.calls[-1][2] or {}).get(rules.HEADER)


@pytest.mark.parametrize("door", DOORS)
def test_the_agent_server_gets_the_list_with_every_other_call(backend, door):
    asyncio.run(DOORS[door]("notes/other.txt"))
    assert rules.from_header(backend.calls[-1][2][rules.HEADER]) == tuple(PATHS)


@pytest.mark.parametrize("door", DOORS)
def test_with_no_list_nothing_changes(backend, door):
    backend.cfg = {}
    asyncio.run(DOORS[door]("ledger/a.txt"))
    assert backend.calls[-1][2] is None


@pytest.mark.parametrize("cfg", [{"denied_access": "junk"}, RuntimeError("down")], ids=["malformed", "unreadable"])
@pytest.mark.parametrize("door", DOORS)
def test_a_list_that_cannot_be_read_closes_everything(backend, door, cfg):
    backend.cfg = cfg
    assert _refused(door, "open/notes.txt")["code"] == "denied_access"


def test_listed_paths_are_not_in_the_tree_and_not_in_the_count(backend):
    body = asyncio.run(DOORS["list"]("/home/developer"))
    assert [n["path"] for n in body["tree"]] == ["notes", "ledger-old.txt"]
    assert [n["path"] for n in body["tree"][0]["children"]] == ["notes/other.txt"]
    assert body["tree"][0]["file_count"] == 1 and body["total_files"] == 2
    assert "ledger/" not in json.dumps(body)
    backend.tier = policy.OWNER
    body = asyncio.run(DOORS["list"]("/home/developer"))
    assert len(body["tree"]) == 3 and body["total_files"] == 5


@pytest.mark.parametrize("door", ["write", "download", "list"])
def test_what_the_agent_server_refused_is_told_and_audited_the_same(backend, door):
    backend.answer = _Response({"detail": {"code": "denied_access", "message": "no"}}, 403)
    assert _refused(door, "door/a.txt")["code"] == "denied_access"
    assert backend.audit[-1][3]["rule"] == "denied_access"


# ---- the agent server: where links really lead ------------------------------------------

@pytest.fixture
def agent(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("_test1636_agent_files", str(_ROUTER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    base = (tmp_path / "home").resolve()
    for rel in ("ledger/a.txt", "notes/plan.txt", "notes/other.txt"):
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text("old")
    (base / "door").symlink_to(base / "ledger")
    (base / "vault").symlink_to(base / "real")
    (base / "real").mkdir()
    (base / "real/b.txt").write_text("old")
    os.link(base / "notes/plan.txt", base / "twin.txt")
    monkeypatch.setattr(mod, "_HOME", base)
    app = FastAPI()
    app.include_router(mod.router)
    client = TestClient(app)

    def ask(method, route, path, header=rules.to_header([*PATHS, "vault"]), **kw):
        headers = {} if header is None else {rules.HEADER: header}
        return client.request(method, route, params={"path": path}, headers=headers, **kw)
    ask.base = base
    return ask


VERBS = {
    "list": ("GET", "/api/files", {}), "download": ("GET", "/api/files/download", {}),
    "preview": ("GET", "/api/files/preview", {}), "write": ("PUT", "/api/files", {"json": {"content": "new"}}),
    "mkdir": ("POST", "/api/files/mkdir", {}), "delete": ("DELETE", "/api/files", {}),
}


def _held(r):
    return r.status_code == 403 and r.json()["detail"]["code"] == "denied_access"


@pytest.mark.parametrize("verb", VERBS)
@pytest.mark.parametrize("path", ["ledger", "ledger/a.txt", "door/a.txt", "door/new", "real/b.txt", "real"])
def test_a_path_that_leads_to_a_listed_one_is_refused(agent, verb, path):
    method, route, kw = VERBS[verb]
    assert _held(agent(method, route, path, **kw)), (verb, path)
    assert (agent.base / "ledger/a.txt").read_text() == "old" and (agent.base / "real/b.txt").exists()


@pytest.mark.parametrize("verb", ["download", "preview", "write"])
def test_a_second_name_of_a_listed_file_is_refused(agent, verb):
    method, route, kw = VERBS[verb]
    assert _held(agent(method, route, "twin.txt", **kw))


def test_a_folder_that_holds_one_is_not_deleted(agent):
    assert _held(agent("DELETE", "/api/files", "notes"))


def test_the_tree_leaves_them_out(agent):
    body = agent("GET", "/api/files", str(agent.base)).json()
    assert [n["path"] for n in body["tree"]] == ["notes"]
    assert [n["path"] for n in body["tree"][0]["children"]] == ["notes/other.txt"]
    assert body["total_files"] == 1


@pytest.mark.parametrize("verb", VERBS)
def test_a_header_that_cannot_be_read_refuses(agent, verb):
    method, route, kw = VERBS[verb]
    assert _held(agent(method, route, "notes/other.txt", header="%%%", **kw))


def test_with_no_header_and_beside_the_list_the_routes_answer_as_before(agent):
    assert agent("GET", "/api/files/download", "ledger/a.txt", header=None).status_code == 200
    assert agent("GET", "/api/files/download", "notes/other.txt").status_code == 200
    assert agent("PUT", "/api/files", "notes/new.txt", json={"content": "new"}).status_code == 200
