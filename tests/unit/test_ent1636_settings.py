"""Saving and clearing what an owner keeps for themselves (trinity-enterprise#1636).

Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import dependencies as dep
from models import User
from routers import agent_config
from services import command_allow_list_service
from services import denied_access as rules
from services import denied_access_service as lists
from services import denied_access_settings as svc
from services import tool_access_profiles as tap
from services import turn_tier_service as T
from services.agent_service import helpers, tool_access
from utils import run_limits

pytestmark = pytest.mark.unit

A = "agent-a"


class _Rows:
    def __init__(self):
        self.raw, self.lose, self.system, self.schedules = None, False, False, []

    @property
    def cfg(self):
        return json.loads(self.raw) if self.raw else {}

    def get_tool_access_row(self, agent):
        return {"guardrails_raw": self.raw, "guardrails": self.cfg, "read_only": False,
                "read_only_config": None} if agent == A else None

    def write_tool_access_row(self, agent, *, expected_guardrails_raw, expected_read_only, guardrails, read_only, **k):
        if self.lose:
            self.raw = json.dumps(dict(self.cfg, max_turns_chat=77))
        if expected_guardrails_raw != self.raw:
            return False
        self.raw = json.dumps(guardrails) if guardrails else None
        return True

    def get_guardrails_config(self, agent, strict=False):
        return self.cfg

    def can_user_share_agent(self, username, agent):
        return username in ("owner", "admin")

    def is_system_agent(self, agent):
        return self.system

    def get_agent_owner(self, agent):
        return {"owner_username": "owner"} if agent == A else None

    def list_agent_schedules(self, agent):
        return self.schedules


class _Box:
    """The container: a status, the vendored module over a temp file, one exec."""

    def __init__(self, tmp_path):
        self.status, self.mode, self.id, self.calls = "running", "ok", "c1", []
        self.path = str(tmp_path / "denied.json")
        self.home = tmp_path

    async def exec(self, container_name, command, timeout=60, *, environment=None, user="developer"):
        self.calls.append((container_name, command, user))
        if self.mode == "old_image":
            return {"exit_code": 2, "timed_out": False, "output": "[Errno 2] No such file or directory"}
        if self.mode == "down":
            return {"exit_code": 137, "timed_out": True, "output": ""}
        assert command[:4] == lists.CONTAINER_COMMAND
        answer = rules.command(command[4:], self.path, str(self.home))
        return {"exit_code": 0, "timed_out": False, "output": json.dumps(answer) + "\n"}


def _person(username="owner", scope=None, role="user", **extra):
    return User(id=1, username=username, role=role, email=f"{username}@example.com", mcp_scope=scope, **extra)


@pytest.fixture
def world(monkeypatch, tmp_path):
    rows, box, audit, runtime = _Rows(), _Box(tmp_path), [], {"is": "claude-code"}
    (tmp_path / "ledger").mkdir()
    monkeypatch.setattr(svc, "db", rows)
    for name in ("can_user_share_agent", "is_system_agent", "get_agent_owner"):
        monkeypatch.setattr(dep.db, name, getattr(rows, name))
    monkeypatch.setattr(dep, "agent_may_reach", lambda *a, **k: True)
    monkeypatch.setattr(svc, "get_agent_container", lambda name: box if name == A else None)
    monkeypatch.setattr(svc, "read_agent_runtime", lambda name: runtime["is"])
    monkeypatch.setattr(command_allow_list_service, "execute_command_in_container", box.exec)

    async def log(**fields):
        audit.append(fields)
    monkeypatch.setattr(svc.platform_audit_service, "log", log)
    return SimpleNamespace(rows=rows, box=box, audit=audit, runtime=runtime)


def save(paths=("ledger",), tools=(), who=None, **kw):
    return asyncio.run(svc.save(A, list(paths), list(tools), who or _person(), **kw))


def clear(who=None):
    return asyncio.run(svc.clear(A, who or _person()))


def refused(call, *a, **kw):
    with pytest.raises(HTTPException) as exc:
        call(*a, **kw)
    return exc.value


def held(world):
    return world.rows.cfg.get("denied_access")


# ---- who ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("call", [save, clear])
@pytest.mark.parametrize("scope", ["user", "agent", "system", "connector", "ops", "new_scope"])
def test_no_key_changes_the_list(world, call, scope):
    key = _person(scope=scope, agent_name=A if scope == "agent" else None)
    assert refused(call, who=key).status_code == 403
    assert world.rows.raw is None and world.box.calls == [] and world.audit == []


@pytest.mark.parametrize("call", [save, clear, lambda who: asyncio.run(svc.get_view(A, who))])
def test_only_the_owner_or_an_admin(world, call):
    assert refused(call, who=_person("mate")).status_code == 403
    call(who=_person("admin", role="admin"))


def test_an_agents_own_key_does_not_read_it(world):
    assert refused(lambda: asyncio.run(svc.get_view(A, _person(scope="agent", agent_name=A)))).status_code == 403


def test_the_system_agent_has_none(world):
    world.rows.system = True
    assert refused(save).status_code == 403


# ---- a save --------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["mcp__a__b", "mcp__a__b__*"])
def test_a_saved_name_that_holds_two_underscores_covers_what_is_under_it(world, raw):
    save([], [raw])
    assert held(world)["tools"] == ["mcp__a__b"]
    in_container = rules.load(str(world.box.path))["tools"]
    assert in_container == ["mcp__a__b"]
    for tool in ("mcp__a__b", "mcp__a__b__pay"):
        assert rules.tool_listed(in_container, tool)
    assert not rules.tool_listed(in_container, "mcp__a__c")


def test_a_save_is_stored_put_in_the_container_and_audited(world):
    view = save(["ledger", "gone.txt"], ["WebFetch"])
    assert held(world) == {"seq": 1, "paths": ["ledger", "gone.txt"], "tools": ["WebFetch"], "applied_to": "c1"}
    assert rules.load(world.box.path)["rev"] == view["revision"] == rules.revision(["ledger", "gone.txt"], ["WebFetch"])
    assert view["paths"] == [{"path": "ledger", "found": True}, {"path": "gone.txt", "found": False}]
    assert view["applied"] is True and view["restart_required"] is False
    name, _command, user = world.box.calls[-1]
    assert name == f"agent-{A}" and user == "root"
    (row,) = world.audit
    assert row["event_action"] == "denied_access_change" and row["target_id"] == A
    assert row["details"]["from"] == {"paths": [], "tools": []}
    assert row["details"]["to"] == {"paths": ["ledger", "gone.txt"], "tools": ["WebFetch"]}


def test_a_second_save_of_the_same_list_changes_nothing(world):
    save()
    raw = world.rows.raw
    save()
    assert world.rows.raw == raw and len(world.audit) == 1


@pytest.mark.parametrize("mode", ["down", "old_image"])
def test_a_list_that_did_not_reach_the_container_stays_and_says_so(world, mode):
    world.box.mode = mode
    view = save()
    assert held(world) == {"seq": 1, "paths": ["ledger"], "tools": []}
    assert view["applied"] is False and view["restart_required"] is True
    assert (view["supported"] is False) == (mode == "old_image")
    assert world.audit[-1]["details"]["applied"] is False
    world.box.mode = "ok"
    assert save()["applied"] is True                       # the same list again puts it there
    assert held(world)["applied_to"] == "c1"


def test_a_stopped_agent_gets_it_at_its_next_start(world):
    world.box.status = "exited"
    view = save()
    assert view["applied"] is None and world.box.calls == [] and held(world)["seq"] == 1


@pytest.mark.parametrize("paths, tools, field", [(["/etc/passwd"], [], "paths"), (["a/../../b"], [], "paths"),
                                                 ([], ["Nope"], "tools"), ("ledger", [], "paths")])
def test_a_bad_entry_is_named_and_nothing_is_stored(world, paths, tools, field):
    err = refused(lambda: asyncio.run(svc.save(A, paths, tools, _person())))
    assert err.status_code == 422 and err.detail["field"] == field and err.detail["code"] and err.detail["message"]
    assert world.rows.raw is None


def test_a_list_changed_elsewhere_is_not_overwritten(world):
    save()
    assert refused(save, ["other"], expected_seq=0).detail["code"] == "denied_access_changed"
    world.rows.lose = True
    assert refused(save, ["other"], expected_seq=1).status_code == 409
    assert held(world)["paths"] == ["ledger"]


def test_the_other_guardrails_stay(world):
    world.rows.raw = json.dumps({"max_turns_chat": 50, "allowed_commands": {"seq": 1, "entries": []}})
    save()
    clear()
    assert {k: v for k, v in world.rows.cfg.items() if k != "denied_access"} == {
        "max_turns_chat": 50, "allowed_commands": {"seq": 1, "entries": []}}


# ---- clearing ---------------------------------------------------------------------------------------

def test_clearing_empties_it_everywhere_and_the_counter_goes_on(world):
    save()
    view = clear()
    assert (held(world)["seq"], held(world)["paths"]) == (2, [])
    assert view["applied"] is True and rules.load(world.box.path)["paths"] == []
    assert not lists.agent_list(world.rows, A).active


def test_a_value_nobody_can_read_is_shown_as_that_and_can_be_cleared(world):
    world.rows.raw = json.dumps({"denied_access": {"seq": 7, "paths": "x"}})
    view = asyncio.run(svc.get_view(A, _person()))
    assert view["readable"] is False and view["paths"] == [] and view["applied"] is False
    clear()
    assert held(world)["seq"] == 8 and lists.agent_list(world.rows, A).readable


def test_the_way_out_is_an_open_route_for_a_signed_in_owner(world):
    save()
    app, caller = FastAPI(), {"user": _person()}
    app.include_router(agent_config.router)
    app.dependency_overrides[dep.get_current_user] = lambda: caller["user"]
    client = TestClient(app)
    caller["user"] = _person(scope="user")
    assert client.delete(f"/api/agents/{A}/denied-access").status_code == 403
    caller["user"] = _person("stranger")
    assert client.delete(f"/api/agents/{A}/denied-access").status_code == 404
    caller["user"] = _person()
    assert client.delete(f"/api/agents/{A}/denied-access").status_code == 200
    assert held(world)["paths"] == []


# ---- another runtime --------------------------------------------------------------------------------

def test_another_runtime_names_the_schedules_that_stop(world, monkeypatch):
    world.runtime["is"] = "codex"
    world.rows.schedules = [SimpleNamespace(name=n, enabled=n != "off") for n in ("own", "mates", "off", "broken")]
    tiers = {"own": (T.OWNER, None), "mates": (T.OWNER, T.SEAT)}
    monkeypatch.setattr(T, "schedule_run_tier", lambda _db, _a, s: T.RunTier(*tiers[s.name], "x", 1))
    view = save()
    assert view["holds_turns"] is False and view["stopped_schedules"] == ["mates", "broken"]
    world.box.mode = "old_image"
    assert save(["other"])["restart_required"] is False
    world.runtime["is"] = "claude-code"
    assert asyncio.run(svc.get_view(A, _person()))["stopped_schedules"] == []


# ---- the other readers and writers of the row -----------------------------------------------------------

STORED = {"seq": 4, "paths": ["ledger"], "tools": []}


@pytest.mark.parametrize("cfg", [
    {"denied_access": STORED},
    {"denied_access": STORED, "tool_access": {"profile": "custom", "custom": {"tools": []}}, "disallowed_tools": ["X"]}])
def test_every_other_writer_keeps_it(cfg):
    assert tap.merge_guardrails_put(cfg, {"max_turns_chat": 50})["denied_access"] == STORED
    assert run_limits.stored_with_set(cfg, {"max_turns_chat": 60})["denied_access"] == STORED
    assert tap.plan_selection(cfg, False, "workspace_only")[0]["denied_access"] == STORED


def test_the_guardrails_routes_do_not_name_or_show_it(world, monkeypatch):
    world.rows.raw = json.dumps({"denied_access": STORED})
    assert "denied_access" not in tap.public_guardrails_view(world.rows.cfg)
    with pytest.raises(HTTPException):
        agent_config._validate_guardrails_payload({"denied_access": STORED})
    monkeypatch.setattr(agent_config, "get_agent_container", lambda name: world.box)
    monkeypatch.setattr(agent_config, "assert_agent_owner", lambda *a, **k: None)
    monkeypatch.setattr(tool_access, "db", world.rows)
    answer = asyncio.run(agent_config.set_agent_guardrails(A, {"max_turns_chat": 60}, _person()))
    assert "denied_access" not in answer["guardrails"] and held(world) == STORED
    assert tap.DENIED_ACCESS_KEY == rules.CONFIG_KEY


def test_the_owner_sees_how_many_where_the_setting_is_not_offered(world, monkeypatch):
    world.rows.raw = json.dumps({"denied_access": STORED})
    monkeypatch.setattr(tool_access, "db", world.rows)
    monkeypatch.setattr(tool_access, "_container_or_404", lambda name: world.box)
    monkeypatch.setattr(tool_access, "_view", lambda *a: {})
    assert asyncio.run(tool_access.get_tool_access_logic(A)) == {
        "denied_access": {"active": True, "entries": 1}}


def test_the_next_start_replaces_only_a_container_without_the_list(world, monkeypatch):
    monkeypatch.setattr(helpers, "db", world.rows)

    def born(cfg, cid="c1"):
        return SimpleNamespace(id=cid, attrs={"Config": {"Env": ["AGENT_GUARDRAILS=" + json.dumps(cfg)]}})
    world.rows.raw = json.dumps({"max_turns_chat": 50})
    save()
    before = {"max_turns_chat": 50}
    assert helpers.check_guardrails_env_matches(born(before), A)
    assert not helpers.check_guardrails_env_matches(born(before, "c2"), A)
    assert helpers.check_guardrails_env_matches(born(world.rows.cfg, "c2"), A)
    world.box.mode = "down"
    save(["other"])
    assert not helpers.check_guardrails_env_matches(born(before), A)
