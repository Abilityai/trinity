"""Saving the commands an owner allows for every turn (trinity-enterprise#1637).

`services/command_allow_list_service.py` is the one place the list is written:
a signed-in session only, the owner or an admin only, validated with the code
the guard runs, stored by compare-and-set with a counter that only grows, put
into a running container by a root exec, and audited. An entry that is added or
changed must reach the running container or nothing is stored; a removal is
always stored. The turn answer names the list's revision only while the setting
is offered. No other writer of the guardrails row may drop the list.

Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import dependencies as dep
from db_harness import db_backend  # noqa: F401  (the real-database fixture)
from routers import agent_config
from services import command_allow_list as acl
from services import command_allow_list_service as svc
from services import tool_access_profiles as tap
from services import turn_tier_service as tts
from services.agent_service import helpers, tool_access
from utils import run_limits

pytestmark = pytest.mark.unit

_BACKEND = Path(svc.__file__).resolve().parents[1]
A = "agent-a"
PLAIN = {"program": "resources/search/run.sh", "script": None, "options": []}
INTERP = {"program": "venv/bin/python", "script": "tools/search.py", "options": []}
OTHER = {"program": "tools/report.sh", "script": None, "options": ["--json"]}


class _Rows:
    """The guardrails row, with the real compare-and-set rule."""

    def __init__(self, guardrails=None):
        self.raw = json.dumps(guardrails) if guardrails else None
        self.lose_next_write = False
        self.writes, self.lose_write_number, self.system_agent = 0, None, False

    @property
    def cfg(self):
        return json.loads(self.raw) if self.raw else {}

    def get_tool_access_row(self, agent):
        if agent != A:
            return None
        return {"guardrails_raw": self.raw, "guardrails": self.cfg, "read_only": False, "read_only_config": None}

    def write_tool_access_row(self, agent, *, expected_guardrails_raw, expected_read_only, guardrails,
                              read_only, **kwargs):
        self.writes += 1
        if self.lose_next_write or self.writes == self.lose_write_number:   # another save landed in between
            self.lose_next_write = False
            self.raw = json.dumps(dict(self.cfg, max_turns_chat=77))
        if agent != A or expected_guardrails_raw != self.raw:
            return False
        self.raw = json.dumps(guardrails) if guardrails else None
        return True

    def get_guardrails_config(self, agent, strict=False):
        return self.cfg

    def can_user_share_agent(self, username, agent):
        return username in ("owner", "admin")

    def is_system_agent(self, agent):
        return self.system_agent


class _Container:
    """The agent's container as the service reaches it: a status and one root exec."""

    def __init__(self, status="running", mode="ok"):
        self.status, self.mode = status, mode
        self.on_exec = None       # something that happens while the exec runs
        self.file = None          # what /opt/trinity/command-allow-list.json holds
        self.calls = []

    async def exec(self, container_name, command, timeout=60, *, environment=None, user="developer"):
        self.calls.append({"name": container_name, "command": command, "user": user})
        if self.on_exec:
            self.on_exec()
        if self.mode == "old_image":
            return {"exit_code": 2, "timed_out": False,
                    "output": "python3: can't open file '/opt/trinity/hooks/command_allow_list.py': [Errno 2] No such file or directory"}
        if self.mode == "down":
            return {"exit_code": 137, "timed_out": True, "output": ""}
        answer = {"supported": True}
        if command[-2] == "write":
            payload = json.loads(command[-1])
            if self.file and self.file["seq"] > payload["seq"]:
                answer.update(written=False, reason="newer")
            else:
                self.file = payload
                answer["written"] = True
        entries = self.file["entries"] if self.file else []
        answer.update(seq=self.file["seq"] if self.file else 0, rev=acl.revision(entries) if self.file else None,
                      error=None if self.file else "missing", states=["ok"] * len(entries), locks=[])
        return {"exit_code": 0, "timed_out": False, "output": json.dumps(answer) + "\n"}


def _person(username="owner", role="user", scope=None, **extra):
    fields = dict(id=1, username=username, role=role, email=f"{username}@example.com", mcp_scope=scope,
                  agent_name=None, connector_agent=None, portal_delegate=False, is_event_loopback=False,
                  vouched_source_agent=None)
    fields.update(extra)
    return SimpleNamespace(**fields)


@pytest.fixture
def world(monkeypatch):
    rows, box, audit = _Rows(), _Container(), []
    monkeypatch.setattr(svc, "db", rows)
    for name in ("can_user_share_agent", "is_system_agent"):
        monkeypatch.setattr(dep.db, name, getattr(rows, name))
    monkeypatch.setattr(dep, "agent_may_reach", lambda *a, **k: True)
    monkeypatch.setattr(svc, "get_agent_container", lambda name: box if name == A and box.status else None)
    monkeypatch.setattr(svc, "execute_command_in_container", box.exec)

    async def log(**fields):
        audit.append(fields)
    monkeypatch.setattr(svc.platform_audit_service, "log", log)
    svc.register_availability(lambda: True)
    yield SimpleNamespace(rows=rows, box=box, audit=audit)
    svc.clear_availability()


def save(entries, who=None, agent=A, **kwargs):
    return asyncio.run(svc.set_entries(agent, entries, who or _person(), **kwargs))


def refused(entries, who=None, agent=A, **kwargs):
    with pytest.raises(HTTPException) as exc:
        save(entries, who, agent, **kwargs)
    return exc.value


# ---- who may save -----------------------------------------------------------------------------

@pytest.mark.parametrize("scope", ["user", "agent", "system", "connector", "portal_delegate", "ops", "new_scope"])
def test_no_key_saves_the_list_whatever_it_is_a_key_of(world, scope):
    key = _person(scope=scope, agent_name=A if scope == "agent" else None)
    err = refused([PLAIN], key)
    assert err.status_code == 403 and "requires an interactive session" in str(err.detail)
    assert world.rows.raw is None and not world.box.calls and not world.audit


def test_a_session_an_agent_vouches_for_does_not_save_it(world):
    assert refused([PLAIN], _person(vouched_source_agent=A)).status_code == 403
    assert world.rows.raw is None


def test_only_the_owner_or_an_admin_saves_it(world):
    assert refused([PLAIN], _person("mate")).status_code == 403
    assert world.rows.raw is None
    assert save([PLAIN], _person("admin", role="admin"))["entries"][0]["program"] == PLAIN["program"]


def test_reading_the_list_is_owner_tier(world):
    save([PLAIN])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(svc.get_view(A, _person("mate")))
    assert exc.value.status_code == 403
    assert asyncio.run(svc.get_view(A, _person()))["entries"][0]["program"] == PLAIN["program"]


# ---- what is stored ---------------------------------------------------------------------------

def test_a_save_stores_the_list_with_a_counter_and_puts_it_in_the_container(world):
    view = save([PLAIN, INTERP])
    assert world.rows.cfg["allowed_commands"] == {"seq": 1, "entries": [PLAIN, INTERP]}
    assert world.box.file == {"seq": 1, "entries": [PLAIN, INTERP]}
    call = world.box.calls[-1]
    assert call["user"] == "root" and call["name"] == f"agent-{A}"
    assert call["command"][:5] == ["/usr/local/bin/python3", "-I", "-S", "/opt/trinity/hooks/command_allow_list.py", "write"]
    assert view["applied"] is True and view["restart_required"] is False
    assert view["revision"] == acl.revision([PLAIN, INTERP]) and view["seq"] == 1
    assert [e["state"] for e in view["entries"]] == ["ok", "ok"]
    assert view["entries"][0]["folders"] == ["resources/search/"]
    assert view["entries"][1]["folders"] == ["tools/", "venv/"]


@pytest.mark.parametrize("script", ["jobs/watch", "jobs/script", "jobs/time"])
def test_an_owners_script_named_like_a_launcher_is_saved(world, script):
    own = {"program": "/bin/bash", "script": script, "options": []}
    save([own])
    assert world.rows.cfg["allowed_commands"]["entries"] == [own]


def test_the_counter_only_grows_also_when_the_list_is_emptied(world):
    save([PLAIN])
    save([])
    assert world.rows.cfg["allowed_commands"] == {"seq": 2, "entries": []}
    save([INTERP])
    assert world.rows.cfg["allowed_commands"]["seq"] == 3 and world.box.file["seq"] == 3


def test_the_other_guardrails_are_kept(world):
    world.rows.raw = json.dumps({"max_turns_chat": 50, "primary_reach": False, "tool_access": {"profile": "full"}})
    save([PLAIN])
    assert {k: v for k, v in world.rows.cfg.items() if k != "allowed_commands"} == {
        "max_turns_chat": 50, "primary_reach": False, "tool_access": {"profile": "full"}}


def test_saving_what_is_stored_writes_nothing(world):
    save([PLAIN])
    calls, audits = len(world.box.calls), len(world.audit)
    save([PLAIN])
    assert world.rows.cfg["allowed_commands"]["seq"] == 1
    assert len(world.audit) == audits
    assert all(c["command"][-1] == "report" for c in world.box.calls[calls:])


@pytest.mark.parametrize("entries, code", [
    ("junk", "allowed_command_invalid"),
    ([PLAIN] * 2, "allowed_command_duplicate"),
    ([dict(PLAIN, program="python3")], "allowed_command_bare_name"),
    ([dict(PLAIN, program="venv/bin/python")], "allowed_command_needs_script"),
    ([dict(PLAIN, program="/usr/bin/env")], "allowed_command_launcher"),
    ([dict(PLAIN, program="deno", script="tools/app.ts")], "allowed_command_config_first"),
    ([dict(PLAIN, program="/usr/local/bin/deno", script="tools/app.ts")], "allowed_command_config_first"),
    ([dict(PLAIN, program="tools/bin/bun1.1")], "allowed_command_config_first"),
    ([dict(PLAIN, program="node_modules/.bin/tsx", script="tools/app.ts")], "allowed_command_config_first"),
    ([dict(PLAIN, program="node_modules/.bin/ts-node", script="tools/app.ts")], "allowed_command_config_first"),
    ([dict(PLAIN, program="R", script="tools/app.R")], "allowed_command_config_first"),
    ([dict(PLAIN, program="/usr/bin/Rscript", script="tools/app.R")], "allowed_command_config_first"),
    ([dict(PLAIN, program="tools/jdk/bin/java21", script="tools/App.java")], "allowed_command_config_first"),
    ([dict(PLAIN, program="/usr/local/bin/node", script="node_modules/.bin/tsx")], "allowed_command_config_first"),
    ([dict(PLAIN, program="/usr/local/bin/node", script="node_modules/tsx/dist/cli.mjs")], "allowed_command_config_first"),
    ([dict(PLAIN, program="node_modules/.bin/vite-node", script="tools/app.ts")], "allowed_command_config_first"),
    ([dict(PLAIN, program="/usr/local/bin/pnpx")], "allowed_command_launcher"),
    ([dict(PLAIN, program="run.sh")], "allowed_command_bare_name"),
    ([dict(PLAIN, program="/home/developer/run.sh")], "allowed_command_in_home"),
    ([dict(PLAIN, program="shared-in/x/run.sh")], "allowed_command_shared_folder"),
    ([dict(PLAIN, program="/tmp/run.sh")], "allowed_command_temp_folder"),
    ([dict(PLAIN, program="a b/run.sh")], "allowed_command_path_invalid"),
    ([dict(PLAIN, options=["$(id)"])], "allowed_command_option_invalid"),
    ([dict(PLAIN, program=f"d{i}/run.sh") for i in range(21)], "allowed_commands_too_many"),
])
def test_a_bad_entry_is_refused_by_name_and_nothing_is_stored(world, entries, code):
    err = refused(entries)
    assert err.status_code == 422 and err.detail["code"] == code and err.detail["message"]
    assert world.rows.raw is None and not world.box.calls


def test_an_agent_that_is_not_there_is_not_found(world):
    assert refused([PLAIN], _person("admin", role="admin"), agent="ghost").status_code == 404


def test_two_saves_at_once_one_wins(world):
    world.rows.lose_next_write = True
    err = refused([PLAIN])
    assert err.status_code == 409 and "allowed_commands" not in world.rows.cfg
    assert not [c for c in world.box.calls if c["command"][-2] == "write"]


# ---- the running container --------------------------------------------------------------------

@pytest.mark.parametrize("mode, status, code", [("down", 503, "allowed_commands_not_applied"),
                                                ("old_image", 409, "allowed_commands_image_too_old")])
def test_an_added_command_that_does_not_reach_the_container_is_not_stored(world, mode, status, code):
    save([PLAIN])
    world.box.mode = mode
    err = refused([PLAIN, INTERP])
    assert err.status_code == status and err.detail["code"] == code
    held = world.rows.cfg["allowed_commands"]
    assert held["entries"] == [PLAIN]                 # as before the save
    assert held["seq"] == 3                           # past the write that may still land late
    assert world.box.file == {"seq": 1, "entries": [PLAIN]}
    assert not [a for a in world.audit if a["details"]["to"] != ["resources/search/run.sh"]]


def test_a_changed_command_counts_as_added(world):
    save([PLAIN])
    world.box.mode = "down"
    assert refused([dict(PLAIN, options=["--json"])]).status_code == 503
    assert world.rows.cfg["allowed_commands"]["entries"] == [PLAIN]


def test_a_removal_is_stored_even_when_the_container_cannot_be_reached(world):
    save([PLAIN, INTERP])
    world.box.mode = "down"
    view = save([PLAIN])
    assert world.rows.cfg["allowed_commands"] == {"seq": 2, "entries": [PLAIN]}
    assert view["applied"] is False and view["restart_required"] is True
    assert world.box.file["entries"] == [PLAIN, INTERP]          # the guard's revision check refuses it now
    assert world.audit[-1]["details"]["applied"] is False


def test_a_save_on_a_stopped_agent_is_stored_for_its_next_start(world):
    world.box.status = "exited"
    view = save([PLAIN])
    assert world.rows.cfg["allowed_commands"] == {"seq": 1, "entries": [PLAIN]}
    assert not world.box.calls
    assert view["running"] is False and view["applied"] is None and view["restart_required"] is False


def test_a_stopped_agents_next_start_recreates_its_container(world, monkeypatch):
    """The key is not one the backend reads live, so a stored change the container
    was not created with makes the start recreate it; the boot step writes the list."""
    world.box.status = "exited"
    monkeypatch.setattr(helpers, "db", world.rows)
    created_with = {"Config": {"Env": ["AGENT_GUARDRAILS=" + json.dumps({"max_turns_chat": 50})]}}
    world.rows.raw = json.dumps({"max_turns_chat": 50})
    assert helpers.check_guardrails_env_matches(SimpleNamespace(attrs=created_with), A) is True
    save([PLAIN])
    assert helpers.check_guardrails_env_matches(SimpleNamespace(attrs=created_with), A) is False


def test_a_container_that_holds_a_newer_list_keeps_it(world):
    """The container refuses a write older than what it holds. An added command
    that was refused this way is not stored; a removal is, and waits for a restart."""
    save([PLAIN, INTERP])
    world.box.file = {"seq": 9, "entries": [OTHER]}
    err = refused([PLAIN, INTERP, OTHER])
    assert err.status_code == 503 and err.detail["code"] == "allowed_commands_not_applied"
    assert world.rows.cfg["allowed_commands"]["entries"] == [PLAIN, INTERP]
    assert world.box.file == {"seq": 9, "entries": [OTHER]}
    view = save([PLAIN])
    assert world.rows.cfg["allowed_commands"]["entries"] == [PLAIN]
    assert view["applied"] is False and view["restart_required"] is True


def test_every_change_leaves_one_audit_row(world):
    save([PLAIN])
    save([PLAIN, OTHER])
    assert len(world.audit) == 2
    row = world.audit[-1]
    assert row["event_action"] == "allowed_commands_change" and row["target_id"] == A
    assert row["event_type"] == svc.AuditEventType.CONFIGURATION and row["actor_user"].username == "owner"
    assert row["details"] == {"from": ["resources/search/run.sh"],
                              "to": ["resources/search/run.sh", "tools/report.sh --json"],
                              "seq": 2, "applied": True}


def test_the_view_says_when_the_container_holds_another_list(world):
    save([PLAIN])
    world.box.file = {"seq": 1, "entries": [OTHER]}
    view = asyncio.run(svc.get_view(A, _person()))
    assert view["applied"] is False and view["restart_required"] is True
    assert [e["state"] for e in view["entries"]] == [None]


# ---- the turn answer --------------------------------------------------------------------------

def test_the_revision_is_named_only_while_the_setting_is_offered(world):
    world.rows.raw = json.dumps({"allowed_commands": {"seq": 3, "entries": [PLAIN]}})
    assert svc.turn_revision(world.rows, A) == acl.revision([PLAIN])
    svc.clear_availability()
    assert svc.turn_revision(world.rows, A) is None
    svc.register_availability(lambda: False)
    assert svc.turn_revision(world.rows, A) is None

    def broken():
        raise RuntimeError("down")
    svc.register_availability(broken)
    assert svc.turn_revision(world.rows, A) is None


@pytest.mark.parametrize("stored", [None, {}, {"allowed_commands": {"seq": 2, "entries": []}},
                                    {"allowed_commands": "junk"}, {"allowed_commands": {"seq": "x", "entries": [PLAIN]}}])
def test_no_list_no_revision(world, stored):
    world.rows.raw = json.dumps(stored) if stored else None
    assert svc.turn_revision(world.rows, A) is None


def test_a_database_that_cannot_be_read_names_no_revision(world):
    class Down:
        def get_guardrails_config(self, agent, strict=False):
            raise RuntimeError("db down")
    assert svc.turn_revision(Down(), A) is None


def _answer(monkeypatch, world, *, tier, shell):
    monkeypatch.setattr(tts, "turn_actor", lambda db, agent, execution=None: (tier, "person", 9))
    monkeypatch.setattr(tts, "shell_allowed", lambda db, agent, t, kind: shell)
    monkeypatch.setattr(tts, "turn_schedule_detail", lambda db, agent, execution, t: {})
    monkeypatch.setattr(tts, "seat_reach_off", lambda db, agent, person: False)
    world.rows.get_execution = lambda run: {"id": run}
    return tts.turn_tier_answer(world.rows, A, "e1")


def test_the_turn_answer_carries_the_revision_for_a_turn_with_no_shell(world, monkeypatch):
    world.rows.raw = json.dumps({"allowed_commands": {"seq": 3, "entries": [PLAIN]}})
    assert _answer(monkeypatch, world, tier=tts.SHARE, shell=False)["commands_rev"] == acl.revision([PLAIN])
    assert "commands_rev" not in _answer(monkeypatch, world, tier=tts.SHARE, shell=True)
    assert "commands_rev" not in _answer(monkeypatch, world, tier=tts.OWNER, shell=True)
    svc.clear_availability()
    assert "commands_rev" not in _answer(monkeypatch, world, tier=tts.SHARE, shell=False)


def test_no_revision_is_named_for_a_turn_the_platform_does_not_know(world, monkeypatch):
    """Review of #5257: naming the revision for an unknown turn too ran nothing, because the
    guard also checks the tier. This pins the first of those two layers."""
    world.rows.raw = json.dumps({"allowed_commands": {"seq": 3, "entries": [PLAIN]}})
    assert _answer(monkeypatch, world, tier=tts.SHARE, shell=False)["commands_rev"]
    assert _answer(monkeypatch, world, tier=tts.UNKNOWN, shell=False) is None


# ---- the locks the Files routes apply ----------------------------------------------------------

def test_the_locks_come_from_the_stored_list(world):
    assert svc.file_locks({}) == {}
    assert svc.file_locks({"allowed_commands": {"seq": 2, "entries": []}}) == {}
    locks = svc.file_locks({"allowed_commands": {"seq": 1, "entries": [PLAIN]}})
    assert locks["lock_hidden"] is True
    assert "/home/developer/resources/search" in locks["owner_dirs"] and "/home/developer/bin" in locks["owner_dirs"]
    svc.clear_availability()                           # a stored list locks whether or not it is offered
    assert svc.file_locks({"allowed_commands": {"seq": 1, "entries": [PLAIN]}}) == locks


# ---- no other writer drops the list ------------------------------------------------------------

STORED = {"seq": 4, "entries": [PLAIN]}


@pytest.mark.parametrize("stored", [
    {"allowed_commands": STORED},
    {"allowed_commands": STORED, "tool_access": {"profile": "custom", "custom": {"tools": []}}, "disallowed_tools": ["WebFetch"]},
])
@pytest.mark.parametrize("body", [{}, {"max_turns_chat": 50}, {"primary_reach": False}])
def test_a_guardrails_save_keeps_the_list_on_both_branches(stored, body):
    assert tap.merge_guardrails_put(stored, body)["allowed_commands"] == STORED


def test_a_guardrails_save_cannot_name_the_list():
    with pytest.raises(HTTPException) as exc:
        agent_config._validate_guardrails_payload({"max_turns_chat": 50, "allowed_commands": {"seq": 9, "entries": []}})
    assert exc.value.status_code == 400 and "allowed_commands" in exc.value.detail


def test_the_guardrails_routes_never_show_the_list(world, monkeypatch):
    world.rows.raw = json.dumps({"allowed_commands": STORED, "max_turns_chat": 50})
    assert "allowed_commands" not in tap.public_guardrails_view(world.rows.cfg)
    monkeypatch.setattr(agent_config, "get_agent_container", lambda name: world.box)
    monkeypatch.setattr(agent_config, "assert_agent_owner", lambda *a, **k: None)
    monkeypatch.setattr(tool_access, "db", world.rows)
    answer = asyncio.run(agent_config.set_agent_guardrails(A, {"max_turns_chat": 60}, _person()))
    assert answer["guardrails"] == {"max_turns_chat": 60}
    assert world.rows.cfg == {"max_turns_chat": 60, "allowed_commands": STORED}


def test_the_other_writers_keep_it():
    cfg = {"allowed_commands": STORED, "max_turns_chat": 50}
    assert run_limits.stored_with_set(cfg, {"max_turns_chat": 60})["allowed_commands"] == STORED
    assert run_limits.stored_with_declared(cfg, {"max_turns_chat": 60})["allowed_commands"] == STORED
    assert run_limits.carry_declared(cfg, dict(cfg))["allowed_commands"] == STORED
    new_cfg, _ = tap.plan_selection(cfg, False, "workspace_only")
    assert new_cfg["allowed_commands"] == STORED


# Every call that writes the guardrails row, by file. A new writer must be read
# for whether it keeps `allowed_commands`, then listed here.
KNOWN_WRITERS = {
    "services/command_allow_list_service.py": 1,       # `_write_row`: the save and its roll-back
    "services/denied_access_settings.py": 1,           # `_write_row`: what the owner keeps for themselves
    "services/agent_service/tool_access.py": 3,        # profile, PUT /guardrails, PUT /run-limits
    "services/agent_service/crud.py": 1,               # declared run limits on a new agent
    "services/system_apply/run_limits.py": 1,          # a manifest's run limits
}


def test_every_writer_of_the_guardrails_row_is_known():
    found = {}
    for path in sorted(_BACKEND.rglob("*.py")):
        rel = path.relative_to(_BACKEND).as_posix()
        if rel.startswith(("enterprise/", "db/", "migrations/", "tests/")) or rel == "database.py":
            continue
        count = sum(1 for node in ast.walk(ast.parse(path.read_text()))
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("write_tool_access_row", "set_guardrails_config"))
        if count:
            found[rel] = count
    assert found == KNOWN_WRITERS


def test_a_new_agent_starts_with_no_list():
    """Creation builds the row from the template's run limits only."""
    assert "allowed_commands" not in run_limits.stored_with_declared({}, {"max_turns_chat": 50})
    assert svc.stored({}) == {"seq": 0, "entries": []}


def test_the_two_modules_name_one_key():
    assert tap.ALLOWED_COMMANDS_KEY == acl.CONFIG_KEY == "allowed_commands"


# ---- review round 2026-12-15 ----------------------------------------------------------------

def _created_with(cfg, container_id="c1"):
    return SimpleNamespace(id=container_id, attrs={"Config": {"Env": ["AGENT_GUARDRAILS=" + json.dumps(cfg)]}})


@pytest.fixture
def drift(world, monkeypatch):
    """The start path's own question: must this container be replaced?"""
    monkeypatch.setattr(helpers, "db", world.rows)
    world.box.id = "c1"
    world.rows.raw = json.dumps({"max_turns_chat": 50})
    return lambda container: not helpers.check_guardrails_env_matches(container, A)


def test_a_save_the_running_container_took_does_not_replace_it_at_the_next_start(world, drift):
    born = _created_with({"max_turns_chat": 50})
    assert not drift(born)
    save([PLAIN])
    assert world.rows.cfg["allowed_commands"] == {"seq": 1, "entries": [PLAIN], "applied_to": "c1"}
    assert not drift(born)
    assert drift(_created_with({"max_turns_chat": 50}, "c2"))          # another container never got it
    save([PLAIN, OTHER])
    save([OTHER])
    save([])
    assert world.rows.cfg["allowed_commands"] == {"seq": 4, "entries": [], "applied_to": "c1"}
    assert not drift(born)


def test_another_rule_that_changed_still_replaces_it(world, drift):
    born = _created_with({"max_turns_chat": 50})
    save([PLAIN])
    world.rows.raw = json.dumps(dict(world.rows.cfg, max_turns_chat=60))
    assert drift(born)


def test_a_change_the_container_did_not_take_replaces_it_at_the_next_start(world, drift):
    born = _created_with({"max_turns_chat": 50})
    save([PLAIN, INTERP])
    world.box.mode = "down"
    save([PLAIN])                                      # a removal: stored, not applied
    assert "applied_to" not in world.rows.cfg["allowed_commands"]
    assert drift(born)


def test_a_failed_save_leaves_a_list_the_next_start_puts_right(world, drift):
    born = _created_with({"max_turns_chat": 50})
    save([PLAIN])
    world.box.mode = "down"
    assert refused([PLAIN, INTERP]).status_code == 503
    assert world.rows.cfg["allowed_commands"] == {"seq": 3, "entries": [PLAIN]}
    assert drift(born)                                 # the late write may still land: let the start decide


def test_a_list_saved_while_stopped_is_never_taken_for_the_one_the_container_holds(world, drift):
    """Created with A, changed live to B, then set back to A while stopped: the
    container still holds B, and only the counter tells."""
    world.rows.raw = json.dumps({"max_turns_chat": 50, "allowed_commands": {"seq": 1, "entries": [PLAIN]}})
    born = _created_with(world.rows.cfg)
    assert not drift(born)
    save([OTHER])
    assert not drift(born)
    world.box.status = "exited"
    save([PLAIN])
    assert world.rows.cfg["allowed_commands"] == {"seq": 3, "entries": [PLAIN]}
    assert drift(born)


def test_a_new_container_created_with_the_stored_list_holds_it(world, drift):
    save([PLAIN])                                      # the record names the old container
    assert not drift(_created_with(world.rows.cfg, "c2"))


def test_saving_the_stored_list_again_sends_it_to_a_container_that_missed_it(world):
    world.box.id = "c1"
    save([PLAIN, INTERP])
    world.box.mode = "down"
    assert save([PLAIN])["applied"] is False
    world.box.mode = "ok"
    writes = len(world.audit)
    view = save([PLAIN])
    assert view["applied"] is True and view["restart_required"] is False
    assert world.box.file == {"seq": 2, "entries": [PLAIN]}
    assert world.rows.cfg["allowed_commands"] == {"seq": 2, "entries": [PLAIN], "applied_to": "c1"}
    assert len(world.audit) == writes                  # nothing changed, so no audit row
    calls = len(world.box.calls)
    assert save([PLAIN])["applied"] is True
    assert [c["command"][-1] for c in world.box.calls[calls:]] == ["report"]     # held already: only read


def test_a_roll_back_that_fails_says_the_change_is_stored_and_a_second_save_applies_it(world):
    save([PLAIN])
    world.box.mode = "down"
    world.rows.lose_write_number = world.rows.writes + 2       # the save's write lands, the roll-back's does not
    err = refused([PLAIN, INTERP])
    assert err.status_code == 503 and err.detail["code"] == "allowed_commands_not_applied"
    assert err.detail["message"] == ("The change was saved but did not reach the running agent. "
                                     "Save it again, or restart the agent.")
    world.rows.raw = json.dumps({"allowed_commands": {"seq": 2, "entries": [PLAIN, INTERP]}})   # as the save left it
    world.box.mode = "ok"
    assert save([PLAIN, INTERP])["applied"] is True
    assert world.box.file == {"seq": 2, "entries": [PLAIN, INTERP]}


def test_a_roll_back_never_undoes_a_newer_save(world):
    save([PLAIN])
    world.box.mode = "down"
    newer = {"allowed_commands": {"seq": 7, "entries": [OTHER]}}
    world.box.on_exec = lambda: setattr(world.rows, "raw", json.dumps(newer))
    err = refused([PLAIN, INTERP])
    assert err.status_code == 503 and "nothing was saved" in err.detail["message"]
    assert world.rows.cfg == newer


@pytest.mark.parametrize("mode, entries, applied, restart", [
    ("old_image", [], True, False),        # no list on an image without the check: nothing to apply
    ("down", [], None, False),             # the agent did not answer: unknown, no restart asked for
    ("down", [PLAIN], None, False),
    ("old_image", [PLAIN], False, True),
    ("ok", [], True, False),
])
def test_a_restart_is_asked_for_only_when_one_would_help(world, mode, entries, applied, restart):
    if entries:
        world.rows.raw = json.dumps({"allowed_commands": {"seq": 1, "entries": entries}})
    world.box.mode = mode
    view = asyncio.run(svc.get_view(A, _person()))
    assert (view["applied"], view["restart_required"]) == (applied, restart)


def test_a_list_changed_somewhere_else_is_not_overwritten(world):
    """A tab that loaded the list before another one removed a command would
    put the command back with its next save."""
    save([PLAIN, INTERP])
    save([PLAIN])                                      # the other tab: seq 2
    err = refused([PLAIN, INTERP, OTHER], expected_seq=1)
    assert err.status_code == 409 and err.detail["code"] == "allowed_commands_changed"
    assert world.rows.cfg["allowed_commands"]["entries"] == [PLAIN]
    assert save([PLAIN, OTHER], expected_seq=2)["seq"] == 3


def test_the_system_agents_list_is_the_platforms(world):
    world.rows.system_agent = True
    assert refused([PLAIN]).status_code == 403
    with pytest.raises(HTTPException) as exc:
        asyncio.run(svc.get_view(A, _person()))
    assert exc.value.status_code == 403 and not world.rows.raw


def test_the_real_row_keeps_the_list_its_record_and_the_other_rules(db_backend, monkeypatch):
    """Everything above runs on a stand-in for the row. This one goes through
    the real compare-and-set writer and the real drift check, on a real database."""
    from database import db
    from db_models import UserCreate
    agent = "acl1637-agent"
    db.create_user(UserCreate(username="acl1637-owner", role="operator", email="acl1637-owner@example.com"))
    db.register_agent_owner(agent, "acl1637-owner")
    db.set_guardrails_config(agent, {"max_turns_chat": 50})
    box, audit = _Container(), []
    box.id = "c1"
    monkeypatch.setattr(svc, "get_agent_container", lambda name: box if name == agent else None)
    monkeypatch.setattr(svc, "execute_command_in_container", box.exec)

    async def log(**fields):
        audit.append(fields)
    monkeypatch.setattr(svc.platform_audit_service, "log", log)
    owner = _person(username="acl1637-owner", role="operator")

    view = asyncio.run(svc.set_entries(agent, [PLAIN], owner, expected_seq=0))
    assert view["applied"] is True and view["seq"] == 1
    assert db.get_guardrails_config(agent) == {
        "max_turns_chat": 50, "allowed_commands": {"seq": 1, "entries": [PLAIN], "applied_to": "c1"}}
    assert box.file == {"seq": 1, "entries": [PLAIN]}
    born = lambda cid: SimpleNamespace(id=cid, attrs={"Config": {"Env": [                       # noqa: E731
        "AGENT_GUARDRAILS=" + json.dumps({"max_turns_chat": 50})]}})
    assert helpers.check_guardrails_env_matches(born("c1"), agent) is True
    assert helpers.check_guardrails_env_matches(born("c2"), agent) is False
    svc.register_availability(lambda: True)
    try:
        assert svc.turn_revision(db, agent) == acl.revision([PLAIN])
    finally:
        svc.clear_availability()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(svc.set_entries(agent, [], owner, expected_seq=0))
    assert exc.value.status_code == 409
    assert len(audit) == 1
