"""What "the agent in full" gives a seated person, item by item, on every
runtime (abilityai/trinity-enterprise#1621).

A person an optional module seats on an agent, while the owner's switch is
on, has their turn rated `(owner, seat, them)` (trinity-enterprise#1318). The
platform says so in ONE answer, the turn-tier route's, and each runtime
enforces it with its own consumer:

- Claude Code: the turn-tier hook, before every command, owner MCP tool, MCP
  resource read and owner-only file;
- Claude Code with its hooks skipped: `managed_hooks.require_hooks_or_owner`;
- Gemini CLI, Codex, OpenCode: `turn_scope.require_owner_tier`, once, before
  the CLI starts, at both entry points.

Every cell here hands the consumer the JSON the real route handler returns for
a seated turn (the join), served over real HTTP, so a renamed or reshaped field
fails on both sides instead of leaving two green halves.

What stays the person's is pinned too: a seated person's OWN signed-in session
is refused every owner gate (an owner check never asks the seat), and the Files
routes rate them at share tier, so the Files tab still refuses them `.env`
while their turn can read it through the shell.

The hook cells need a Linux home: on macOS `/home` resolves elsewhere, so the
hook never classes a path as owner-only and never asks the platform. Those
cells assert that the platform WAS asked, so they fail on macOS rather than
pass for the wrong reason.
"""
from __future__ import annotations

import asyncio
import http.server
import importlib.util
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import dependencies as dep
from services import turn_tier_service as tts

# conftest wires the real docker/base-image/agent_server as `agent_server`.
from agent_server.services import (
    claude_code, codex_runtime, gemini_runtime, managed_hooks, opencode_runtime, turn_scope,
)

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_HOOKS = _REPO / "docker/base-image/hooks"
_TABLE = json.loads((_REPO / "src/backend/services/agent_route_tiers.json").read_text())

A = "agent-a"
OWNER, MATE = 1, 9
USERS = {
    OWNER: {"id": OWNER, "username": "owner", "role": "user", "email": "owner@example.com"},
    MATE: {"id": MATE, "username": "mate", "role": "user", "email": "mate@example.com"},
}
BY_NAME = {u["username"]: u for u in USERS.values()}
BY_EMAIL = {u["email"]: u for u in USERS.values()}


class _Db:
    """The database as the rating reads it: one owner, one shared person."""

    def __init__(self, *, guardrails=None):
        self.owners = {A: OWNER}
        self.shares = {("mate", A)}
        self.guardrails = guardrails if guardrails is not None else {}
        self.executions = {}
        self.running = []

    def get_user_by_id(self, uid):
        try:
            user = USERS.get(int(uid))
        except (TypeError, ValueError):
            return None
        return None if user is None else dict(user, suspended_at=None)

    def get_user_by_username(self, username):
        return BY_NAME.get(username)

    def get_user_by_email(self, email):
        return BY_EMAIL.get(email)

    def get_execution(self, run):
        return self.executions.get(run)

    def get_turn_attribution(self, run):
        return self.executions.get(run)

    def get_schedule(self, _sid):
        return None

    def get_guardrails_config(self, agent, strict=False):
        return self.guardrails.get(agent, {})

    def get_running_turn_attribution(self, agent):
        return [r for r in self.running if r["agent_name"] == agent]

    def get_agent_owner(self, agent):
        oid = self.owners.get(agent)
        return None if oid is None else {"owner_id": oid, "owner_username": USERS[oid]["username"]}

    def is_system_agent(self, _agent):
        return False

    def can_user_share_agent(self, username, agent):
        user = BY_NAME.get(username)
        return bool(user) and (user["role"] == "admin" or self.owners.get(agent) == user["id"])

    def can_user_access_agent(self, username, agent):
        return self.can_user_share_agent(username, agent) or (username, agent) in self.shares


def _row(run="exec-1"):
    return {"id": run, "agent_name": A, "source_user_id": MATE, "triggered_by": "chat",
            "schedule_id": "__manual__", "source_channel": None, "source_user_email": None,
            "source_agent_name": None, "continues_execution_id": None, "source_mcp_key_id": None,
            "status": "running"}


class _Seats:
    """The optional module's answer, recording every question it is asked."""

    def __init__(self):
        self.asked = []

    def __call__(self, _db, user_id, agent_name):
        self.asked.append((user_id, agent_name))
        return (user_id, agent_name) == (MATE, A)


@pytest.fixture()
def seats():
    tts.clear_person_tier_providers()
    provider = _Seats()
    tts.register_seat_reach_provider(provider)
    yield provider
    tts.clear_person_tier_providers()


def _route_answer(monkeypatch, guardrails):
    """What `GET /api/agents/{agent}/executions/{run}/turn-tier` returns for a
    seated person's chat turn, through the real handler, as JSON on the wire."""
    import routers.agents as agents_router
    from services import heartbeat_service
    db = _Db(guardrails=guardrails)
    db.executions["exec-1"] = _row()
    db.running = [_row()]
    db.validate_mcp_api_key = lambda key, track_usage=False: {"scope": "agent", "agent_name": A}
    monkeypatch.setattr(agents_router, "db", db, raising=False)
    monkeypatch.setattr(heartbeat_service, "authorize_heartbeat", lambda res, agent: True)
    request = SimpleNamespace(headers={"Authorization": "Bearer agent-key"})
    answer = asyncio.run(agents_router.agent_execution_turn_tier(A, "exec-1", request))
    return json.dumps(answer).encode()


@pytest.fixture()
def answers(monkeypatch, seats):
    on = _route_answer(monkeypatch, {})
    off = _route_answer(monkeypatch, {A: {tts.SEAT_REACH_KEY: False}})
    return {"on": on, "off": off}


class _Platform(http.server.BaseHTTPRequestHandler):
    body = b"{}"
    seen: list = []

    def do_GET(self):  # noqa: N802
        type(self).seen.append((self.path, self.headers.get("Authorization")))
        self.send_response(200)
        self.send_header("Content-Length", str(len(type(self).body)))
        self.end_headers()
        self.wfile.write(type(self).body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def platform(monkeypatch):
    _Platform.body, _Platform.seen = b"{}", []
    server = http.server.HTTPServer(("127.0.0.1", 0), _Platform)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    # The runtimes read the container's environment.
    monkeypatch.setenv("TRINITY_BACKEND_URL", url)
    monkeypatch.setenv("TRINITY_MCP_API_KEY", "agent-key")
    monkeypatch.setattr(turn_scope, "_agent_name", lambda: A)
    yield SimpleNamespace(url=url, serve=lambda body: setattr(_Platform, "body", body))
    server.shutdown()


ASKED = [(f"/api/agents/{A}/executions/exec-1/turn-tier", "Bearer agent-key")]


# ---- the answer itself ------------------------------------------------------------------

def test_the_route_rates_a_seated_turn_owner_with_the_shell_and_says_so_when_off(answers):
    """The premise of every cell below."""
    on, off = json.loads(answers["on"]), json.loads(answers["off"])
    assert (on["tier"], on["kind"], on["shell"]) == ("owner", "seat", True) and "reason" not in on
    assert (off["tier"], off["shell"], off["reason"]) == ("share", False, "seat_reach_off")


# ---- Claude Code: the turn-tier hook ------------------------------------------------------

def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def hook():
    """The hook as the image runs it, its `lib` and `file_path_policy` imports
    served from the repo copies for this module only."""
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(_HOOKS))
        mp.setitem(sys.modules, "lib", _load("lib", _HOOKS / "lib.py"))
        mp.setitem(sys.modules, "file_path_policy", _load("file_path_policy", _HOOKS / "file_path_policy.py"))
        yield _load("_turn_tier_guard_1621", _HOOKS / "turn-tier-guard.py")


def _through_hook(hook, monkeypatch, platform, tmp_path, tool, tool_input):
    """One tool call through the real hook, the platform answering over HTTP.
    Returns (exit code, the deny records' fields, stderr text)."""
    monkeypatch.setattr(sys.modules[hook.deny.__module__], "LOG_PATH", str(tmp_path / "guardrails.jsonl"))
    monkeypatch.setattr(hook, "read_stdin_json", lambda: {"tool_name": tool, "tool_input": tool_input})
    monkeypatch.setattr(hook, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": "exec-1"} if pid != 1 else
        {"AGENT_NAME": A, "TRINITY_MCP_API_KEY": "agent-key", "TRINITY_BACKEND_URL": platform.url}))
    denied, err = [], []
    real_deny = hook.deny
    monkeypatch.setattr(hook, "deny", lambda reason, **fields: (denied.append(fields), real_deny(reason, **fields)))
    monkeypatch.setattr(hook.sys, "stderr", type("E", (), {"write": lambda self, s: err.append(s),
                                                           "flush": lambda self: None})())
    with pytest.raises(SystemExit) as exc:
        hook.run_hook(hook.main)
    return exc.value.code, denied, "".join(err)


SHELL = [("Bash", {"command": "cat /home/developer/.env"})]
MCP = [("mcp__filesystem__read_file", {"path": "/etc/hostname"}),
       ("ReadMcpResourceTool", {"server": "filesystem", "uri": "file:///home/developer/.env"}),
       ("ListMcpResourcesTool", {})]
FILES = [("Read", {"file_path": "/home/developer/.env"}),
         ("Edit", {"file_path": "/home/developer/.env", "old_string": "A=1", "new_string": "A=2"}),
         ("Write", {"file_path": "/home/developer/CLAUDE.md", "content": "x"}),
         ("Read", {"file_path": "/home/developer/.claude/projects/-home-developer/9f2c.jsonl"})]
SEARCHES = [("Grep", {"pattern": "TOKEN"}),
            ("Glob", {"pattern": "**/*.jsonl", "path": "/home/developer"})]


def _ids(cases):
    return [f"{tool}:{json.dumps(arg, sort_keys=True)[:40]}" for tool, arg in cases]


@pytest.mark.parametrize("tool,tool_input", SHELL + MCP + FILES + SEARCHES, ids=_ids(SHELL + MCP + FILES + SEARCHES))
def test_claude_code_a_seated_turn_gets_it(hook, monkeypatch, platform, tmp_path, answers, tool, tool_input):
    """Commands; the owner's MCP servers and their resources; `.env`, the
    instructions and a transcript, read and written; a search of the home. The
    platform is asked every time: the hook decides from the seated answer."""
    platform.serve(answers["on"])
    code, denied, _ = _through_hook(hook, monkeypatch, platform, tmp_path, tool, tool_input)
    assert (code, denied) == (0, []), denied
    assert _Platform.seen == ASKED


@pytest.mark.parametrize("tool,tool_input", SHELL + MCP, ids=_ids(SHELL + MCP))
def test_claude_code_with_the_switch_off_the_shell_and_the_owners_servers_say_so(
        hook, monkeypatch, platform, tmp_path, answers, tool, tool_input):
    platform.serve(answers["off"])
    code, denied, text = _through_hook(hook, monkeypatch, platform, tmp_path, tool, tool_input)
    assert code == 2 and _Platform.seen == ASKED
    expected = "shell_seat_reach_off" if tool == "Bash" else "mcp_seat_reach_off"
    assert denied[0]["code"] == expected and denied[0]["turn_kind"] == "seat_reach_off"
    assert "seated on this agent" in text and "Guardrails" in text


@pytest.mark.parametrize("tool,tool_input", FILES + SEARCHES, ids=_ids(FILES + SEARCHES))
def test_claude_code_with_the_switch_off_the_owner_only_files_are_refused(
        hook, monkeypatch, platform, tmp_path, answers, tool, tool_input):
    platform.serve(answers["off"])
    code, denied, _ = _through_hook(hook, monkeypatch, platform, tmp_path, tool, tool_input)
    assert code == 2 and _Platform.seen == ASKED
    assert denied[0]["code"] in ("owner_only_path", "owner_only_search")


# ---- Claude Code with its hooks skipped -----------------------------------------------------

ENTRY_POINTS = ("execute", "execute_headless")


@pytest.fixture()
def claude(monkeypatch):
    """Claude Code with its hooks skipped (the managed-settings case): the
    runtime's own entry points, the spawn replaced by a recorder."""
    started = []

    async def spawn(*a, **k):
        started.append("exec-1" if "exec-1" in a or k.get("execution_id") == "exec-1" else a)
        return "done", [], claude_code.ExecutionMetadata(), []
    monkeypatch.setattr(claude_code, "execute_claude_code", spawn)
    monkeypatch.setattr(claude_code, "execute_headless_task", spawn)
    monkeypatch.setattr(managed_hooks, "state", lambda: managed_hooks.SKIPPED)
    return SimpleNamespace(runtime=claude_code.ClaudeCodeRuntime(), started=started)


@pytest.mark.parametrize("entry", ENTRY_POINTS)
def test_claude_code_without_its_hooks_a_seated_turn_runs(platform, answers, claude, entry):
    platform.serve(answers["on"])
    asyncio.run(getattr(claude.runtime, entry)(prompt="hi", execution_id="exec-1"))
    # The second question is whether the message may mention files (ent#1916).
    assert claude.started == ["exec-1"] and _Platform.seen == ASKED * 2


@pytest.mark.parametrize("entry", ENTRY_POINTS)
def test_claude_code_without_its_hooks_switched_off_is_refused(platform, answers, claude, entry):
    platform.serve(answers["off"])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(getattr(claude.runtime, entry)(prompt="hi", execution_id="exec-1"))
    assert exc.value.status_code == 403 and exc.value.detail["error_code"] == turn_scope.ERROR_CODE
    assert claude.started == [] and _Platform.seen == ASKED


# ---- Gemini CLI, Codex, OpenCode: the check before the CLI starts ---------------------------

RUNTIMES = {"Gemini CLI": gemini_runtime.GeminiRuntime, "Codex": codex_runtime.CodexRuntime,
            "OpenCode": opencode_runtime.OpenCodeRuntime}


class _PastTheCheck(Exception):
    """The turn got through the runtime's own check; nothing after it runs here."""


@pytest.fixture()
def gate(monkeypatch):
    """The runtimes' real check, wrapped so that a turn it lets through stops
    right after it. What the check decides is not stubbed: it reads the answer
    over HTTP and decides as it does in the image."""
    passed = []
    real = turn_scope.require_owner_tier

    async def checked(runtime, execution_id, **kwargs):
        await real(runtime, execution_id, **kwargs)
        passed.append((runtime, execution_id))
        raise _PastTheCheck()
    monkeypatch.setattr(turn_scope, "require_owner_tier", checked)

    def no_spawn(*a, **k):
        raise AssertionError("the CLI was started")
    for mod in (gemini_runtime, codex_runtime, opencode_runtime):
        monkeypatch.setattr(mod.subprocess, "Popen", no_spawn)
    return passed


def _runtime(monkeypatch, label):
    rt = RUNTIMES[label]()
    monkeypatch.setattr(rt, "is_available", lambda: True)
    return rt


@pytest.mark.parametrize("entry", ENTRY_POINTS)
@pytest.mark.parametrize("label", sorted(RUNTIMES))
def test_a_seated_turn_reaches_the_cli(monkeypatch, platform, answers, gate, label, entry):
    platform.serve(answers["on"])
    rt = _runtime(monkeypatch, label)
    with pytest.raises(_PastTheCheck):
        asyncio.run(getattr(rt, entry)(prompt="hi", execution_id="exec-1"))
    assert gate == [(label, "exec-1")] and _Platform.seen == ASKED


@pytest.mark.parametrize("entry", ENTRY_POINTS)
@pytest.mark.parametrize("label", sorted(RUNTIMES))
def test_with_the_switch_off_the_cli_never_starts_and_the_refusal_says_why(
        monkeypatch, platform, answers, gate, label, entry):
    platform.serve(answers["off"])
    rt = _runtime(monkeypatch, label)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(getattr(rt, entry)(prompt="hi", execution_id="exec-1"))
    assert exc.value.status_code == 403 and gate == [] and _Platform.seen == ASKED
    assert exc.value.detail == {"message": turn_scope.REFUSED_SEAT_REACH_OFF.format(runtime=label),
                                "error_code": turn_scope.ERROR_CODE}


# ---- what stays the person's -----------------------------------------------------------------

SETTINGS_AND_CREDENTIAL_ROUTES = [
    "PUT /api/agents/{agent_name}/guardrails", "PUT /api/agents/{agent_name}/capabilities",
    "PUT /api/agents/{agent_name}/tool-access", "PUT /api/agents/{name}/model",
    "PUT /api/agents/{agent_name}/read-only", "PUT /api/agents/{agent_name}/api-key-setting",
    "POST /api/agents/{agent_name}/credentials/inject", "POST /api/agents/{agent_name}/credentials/import",
    "POST /api/agents/{agent_name}/credentials/export", "GET /api/agents/{agent_name}/credentials/env-drift",
    "GET /api/agents/{agent_name}/mcp-key", "POST /api/agents/{agent_name}/mcp-key/regenerate",
    "POST /api/agents/{agent_name}/ssh-access", "PUT /api/agents/{agent_name}/github-pat",
    "POST /api/agents/{agent_name}/share", "PUT /api/agents/{agent_name}/access-policy",
]


@pytest.mark.parametrize("route", SETTINGS_AND_CREDENTIAL_ROUTES)
def test_the_settings_and_credential_routes_are_declared_owner_tier(route):
    """The census holds each owner row to an owner gate in its handler
    (`test_ent926_agent_route_census.py`); the next test holds every owner gate
    to refusing a seated person."""
    method, path = route.split(" ", 1)
    rows = [r for r in _TABLE.values() if (r["method"], r["path"]) == (method, path)]
    assert len(rows) == 1 and rows[0]["tier"] == "owner", route


@pytest.fixture()
def session(monkeypatch, seats):
    """A seated person's own signed-in session: no key, no turn."""
    db = _Db()
    for name in ("get_user_by_id", "get_user_by_username", "get_user_by_email", "get_guardrails_config",
                 "get_agent_owner", "is_system_agent", "can_user_share_agent", "can_user_access_agent"):
        monkeypatch.setattr(dep.db, name, getattr(db, name))
    person = SimpleNamespace(id=MATE, username="mate", email="mate@example.com", role="user", mcp_scope=None,
                             agent_name=None, connector_agent=None, portal_delegate=False,
                             is_event_loopback=False, vouched_source_agent=None)
    # The premise: this person's own turn on the agent is the seated one.
    assert tts._person_tier(db, MATE, A) == (tts.OWNER, tts.SEAT, MATE)
    seats.asked.clear()
    return person


@pytest.mark.parametrize("gate_name", ["get_owned_agent", "get_owned_agent_by_name"])
def test_a_seated_persons_own_session_is_refused_the_owner_dependencies(session, seats, gate_name):
    with pytest.raises(HTTPException) as exc:
        getattr(dep, gate_name)(A, session)
    assert exc.value.status_code == 404
    assert seats.asked == [], "an owner gate asked the seat"


def test_a_seated_persons_own_session_is_refused_the_owner_check_inside_a_handler(session, seats):
    with pytest.raises(HTTPException) as exc:
        dep.assert_agent_owner(session, A)
    assert exc.value.status_code == 403 and seats.asked == []


def test_the_files_routes_rate_a_seated_person_at_share_tier(session):
    """So the Files tab refuses them `.env`, while their turn reads it through
    the shell: the person's view says both."""
    from services import file_path_policy as policy
    from services.agent_service import files
    assert files._caller_tier(session, A) == policy.SHARE
    assert policy.owner_tier_read("/home/developer/.env")
