"""trinity-enterprise#1385: the owner can see which `.env` names an OpenCode
agent's runtime refused.

An OpenCode agent's `.env` is agent-writable, so the agent server leaves out
every name there that decides where the runtime sends its traffic or what it
loads (`execution_env.is_protected_key`). Until this change the only record of
such a refusal was a warning in the agent's own log. Now:

  1. every name a run environment left out is kept in the agent server's
     memory, names only, with the time it was last left out, so taking the
     line out of `.env` afterwards does not take it out of the record;
  2. the owner-only, human-only `GET /api/agents/{name}/credentials/env-drift`
     carries it: each row says `refused_for_spawn` and `last_refused_at`;
  3. the record is bounded: names the runtime refuses by exact name are always
     kept, names refused as members of a family (`OPENCODE_*`, `BUN_*`, ...)
     up to `REFUSED_FAMILY_NAMES_MAX`, after which `refused_names_truncated`
     says the list is incomplete;
  4. a name is shown in a fixed safe alphabet, so a name crafted with control
     characters, markup or a misleading separator can neither break the
     report nor read as another name, and a long one is cut;
  5. Claude Code, Codex and Gemini agents are unaffected.

Values never appear: not in the report, not in the notice, not in the log.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_MODULE = _ROOT / "docker" / "base-image" / "agent_server" / "services" / "execution_env.py"

pytestmark = pytest.mark.unit

_SECRET = "value-that-must-never-be-shown-7f3c"

# A row of `env_drift_report` before this change, on every runtime.
_ROW_KEYS = {"key", "in_file", "in_process_env", "equal", "suppressed_for_spawn"}
_OWNER_KEYS = {"refused_for_spawn", "last_refused_at"}

# What a shown name may contain: a plain variable name, or the safe escape of
# anything else (letters, digits, `_`, `.`, `-`, `\`), optionally followed by
# the cut marker.
_SHOWN = re.compile(r"[A-Za-z0-9_.\\-]+(?:\.\.\.\[\d+ chars\])?")
_PLAIN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@pytest.fixture(autouse=True)
def _isolate_environ():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def _load(runtime):
    """A fresh copy of the module under a baseline that names ``runtime``, so
    the in-memory record starts empty in every test."""
    spec = importlib.util.spec_from_file_location(
        f"_execution_env_ent1385_owner_{len(sys.modules)}", _MODULE
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.INITIAL_ENV = {"AGENT_RUNTIME": runtime} if runtime else {}
    return mod


def _rows(mod, env_file):
    return {row["key"]: row for row in mod.env_drift_report(env_file)}


# ---------------------------------------------------------------------------
# Each refused name reaches the owner's report
# ---------------------------------------------------------------------------

_REFUSED = (
    # exact names: endpoint, loading and generic loader names
    "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "AGENT_RUNTIME_MODEL", "XDG_CONFIG_HOME",
    "HTTPS_PROXY", "LD_PRELOAD", "NODE_OPTIONS",
    # family members
    "OPENCODE_CONFIG", "OPENCODE_CONFIG_CONTENT", "OPENCODE_DEFAULT_PROVIDER_BASE_URL",
    "OPENCODE_A_NAME_A_LATER_VERSION_ADDS", "BUN_OPTIONS", "GIT_CONFIG_KEY_0",
)


@pytest.mark.parametrize("name", _REFUSED)
def test_each_refused_name_is_reported_to_the_owner(tmp_path, name):
    mod = _load("opencode")
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="{_SECRET}"\nCANARY="kept"\n')

    env = mod.build_execution_env(env_file=env_file)
    assert env.get(name) != _SECRET

    row = _rows(mod, env_file)[name]
    assert row["refused_for_spawn"] is True
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", row["last_refused_at"])
    assert set(row) == _ROW_KEYS | _OWNER_KEYS


def test_a_name_refused_by_the_next_run_is_reported_before_any_run(tmp_path):
    """The file holds it now, so the next run will leave it out: refused, with
    no time yet."""
    mod = _load("opencode")
    env_file = tmp_path / ".env"
    env_file.write_text(f'OPENCODE_CONFIG="{_SECRET}"\n')

    row = _rows(mod, env_file)["OPENCODE_CONFIG"]
    assert row["refused_for_spawn"] is True
    assert row["last_refused_at"] is None


def test_a_refused_name_stays_reported_after_the_agent_removes_it(tmp_path):
    """The record is in the agent server's memory, not in a file the agent can
    write: taking the line out of `.env` afterwards does not take it out."""
    mod = _load("opencode")
    env_file = tmp_path / ".env"
    env_file.write_text(f'ANTHROPIC_BASE_URL="{_SECRET}"\nOPENCODE_CONFIG="{_SECRET}"\n')
    mod.build_execution_env(env_file=env_file)

    env_file.write_text('CANARY="kept"\n')
    rows = _rows(mod, env_file)
    for name in ("ANTHROPIC_BASE_URL", "OPENCODE_CONFIG"):
        assert rows[name]["in_file"] is False
        assert rows[name]["refused_for_spawn"] is True
        assert rows[name]["last_refused_at"]
    assert rows["CANARY"]["refused_for_spawn"] is False


def test_a_refused_name_stays_reported_after_a_later_run_without_it(tmp_path):
    """The agent writes the line, a run leaves it out, the agent removes the
    line, the next run goes ahead, and only then does the owner look: the name
    is still reported, with the time the first run left it out."""
    mod = _load("opencode")
    env_file = tmp_path / ".env"
    env_file.write_text(f'ANTHROPIC_BASE_URL="{_SECRET}"\nOPENCODE_CONFIG="{_SECRET}"\n')
    mod.build_execution_env(env_file=env_file)
    first = mod.refused_at_spawn()

    env_file.write_text('CANARY="kept"\n')
    env = mod.build_execution_env(env_file=env_file)
    assert env["CANARY"] == "kept"

    rows = _rows(mod, env_file)
    for name in ("ANTHROPIC_BASE_URL", "OPENCODE_CONFIG"):
        assert rows[name]["in_file"] is False
        assert rows[name]["refused_for_spawn"] is True
        assert rows[name]["last_refused_at"] == first[name]


def test_an_allowed_name_is_not_reported(tmp_path):
    mod = _load("opencode")
    env_file = tmp_path / ".env"
    allowed = (
        "OPENCODE_PROVIDER_LMSTUDIO_API_KEY", "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL",
        "OPENCODE_OLLAMA_MODELS", "OPENCODE_STALL_TIMEOUT_SEC", "OPENROUTER_API_KEY", "CANARY",
    )
    env_file.write_text("".join(f'{n}="{_SECRET}"\n' for n in allowed))

    env = mod.build_execution_env(env_file=env_file)
    rows = _rows(mod, env_file)
    for name in allowed:
        assert env[name] == _SECRET
        assert rows[name]["refused_for_spawn"] is False
        assert rows[name]["last_refused_at"] is None
    assert mod.refused_names_truncated() is False
    assert mod.refused_env_names(env_file) == []


def test_values_never_reach_the_report_the_notice_or_the_log(tmp_path, caplog):
    mod = _load("opencode")
    env_file = tmp_path / ".env"
    env_file.write_text(
        "".join(f'{n}="{_SECRET}"\n' for n in _REFUSED)
        + f'OPENCODE_PROVIDER_X_API_KEY="{_SECRET}"\nCANARY="{_SECRET}"\n'
    )
    caplog.set_level(logging.DEBUG)

    mod.build_execution_env(env_file=env_file)
    report = mod.env_drift_report(env_file)
    notice = mod.refused_env_names(env_file)

    assert _SECRET not in repr(report)
    assert _SECRET not in repr(notice)
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert _SECRET not in logged
    # and the names themselves did reach the log, so the check above is not
    # vacuous
    assert "OPENCODE_CONFIG" in logged


# ---------------------------------------------------------------------------
# Other runtimes are unaffected
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("runtime", ["claude-code", "claude", "", "codex", "gemini-cli"])
def test_other_runtimes_are_unaffected(tmp_path, runtime):
    mod = _load(runtime)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f'LD_PRELOAD="{_SECRET}"\nHTTPS_PROXY="{_SECRET}"\nOPENCODE_CONFIG="{_SECRET}"\n'
        f'CANARY="kept"\n'
    )
    env = mod.build_execution_env(env_file=env_file)
    assert "LD_PRELOAD" not in env or env["LD_PRELOAD"] != _SECRET
    assert env["CANARY"] == "kept"
    # a Claude, Codex or Gemini agent may still set an `OPENCODE_*` name
    assert env["OPENCODE_CONFIG"] == _SECRET

    report = mod.env_drift_report(env_file)
    assert {frozenset(row) for row in report} == {frozenset(_ROW_KEYS)}
    assert mod.refused_at_spawn() == {}
    assert mod.refused_names_truncated() is None


# ---------------------------------------------------------------------------
# Bounded
# ---------------------------------------------------------------------------

def test_many_refused_names_are_bounded_and_exact_names_always_kept(tmp_path):
    """A flood of family names cannot push an exact name out of the record,
    the family part stops at the cap, and the report says it is incomplete."""
    mod = _load("opencode")
    cap = mod.REFUSED_FAMILY_NAMES_MAX
    env_file = tmp_path / ".env"
    flood = [f"OPENCODE_JUNK_{i:05d}" for i in range(5000)]
    env_file.write_text(
        "".join(f'{n}="{_SECRET}"\n' for n in flood)
        + f'ANTHROPIC_BASE_URL="{_SECRET}"\nLD_PRELOAD="{_SECRET}"\n'
    )
    mod.build_execution_env(env_file=env_file)

    recorded = mod.refused_at_spawn()
    family = [n for n in recorded if n.startswith("OPENCODE_JUNK_")]
    assert len(family) == cap
    assert {"ANTHROPIC_BASE_URL", "LD_PRELOAD"} <= set(recorded)
    assert mod.refused_names_truncated() is True

    # the log notice is bounded too
    notice = mod.refused_env_names(env_file)
    assert len(notice) == cap + 1
    assert notice[-1] == f"(and {5002 - cap} more)"

    # once the agent empties its `.env`, the report holds the record only
    env_file.write_text("")
    report = mod.env_drift_report(env_file)
    assert len(report) == cap + 2


def test_an_exact_name_refused_after_the_flood_is_still_recorded(tmp_path):
    mod = _load("opencode")
    cap = mod.REFUSED_FAMILY_NAMES_MAX
    env_file = tmp_path / ".env"
    env_file.write_text("".join(f'OPENCODE_JUNK_{i}="x"\n' for i in range(cap * 3)))
    mod.build_execution_env(env_file=env_file)
    env_file.write_text(f'OPENAI_BASE_URL="{_SECRET}"\n')
    mod.build_execution_env(env_file=env_file)
    env_file.write_text("")
    assert _rows(mod, env_file)["OPENAI_BASE_URL"]["refused_for_spawn"] is True


# ---------------------------------------------------------------------------
# A managed model source (trinity-enterprise#1350) refuses more names
# ---------------------------------------------------------------------------

def _load_on_source():
    """OpenCode on a managed model source: the baseline holds the source's own
    names, which only the platform sets."""
    mod = _load("opencode")
    mod.INITIAL_ENV = {
        "AGENT_RUNTIME": "opencode",
        "TRINITY_MODEL_SOURCE": "managed",
        "TRINITY_MODEL_SOURCE_BASE_URL": "https://source.example.com",
        "TRINITY_MODEL_SOURCE_API_KEY": "platform-key-4e1d",
    }
    return mod


_SOURCE_REFUSED = (
    # exact names
    "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENCODE_OLLAMA_BASE_URL",
    "OPENCODE_OLLAMA_MODELS",
    # family members
    "OPENCODE_PROVIDER_ACME_BASE_URL", "OPENCODE_PROVIDER_ACME_NPM",
    "TRINITY_MODEL_SOURCE_BASE_URL", "TRINITY_EXTRA_SECRET_PREFIXES",
)


@pytest.mark.parametrize("name", _SOURCE_REFUSED)
def test_a_name_the_source_refuses_is_reported_to_the_owner(tmp_path, name):
    """The list shows what a run left out, so the names only the platform sets
    on a managed source are on it too, and stay after the line is removed."""
    mod = _load_on_source()
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="{_SECRET}"\nCANARY="kept"\n')

    env = mod.build_execution_env(env_file=env_file)
    assert env.get(name) != _SECRET
    assert name in mod.refused_env_names(env_file)

    env_file.write_text('CANARY="kept"\n')
    row = _rows(mod, env_file)[name]
    assert row["refused_for_spawn"] is True
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", row["last_refused_at"])


@pytest.mark.parametrize("name", ["OPENCODE_PROVIDER_ACME_BASE_URL", "OPENROUTER_API_KEY"])
def test_off_a_source_the_same_name_is_taken_and_not_reported(tmp_path, name):
    mod = _load("opencode")
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="{_SECRET}"\n')

    assert mod.build_execution_env(env_file=env_file)[name] == _SECRET
    row = _rows(mod, env_file)[name]
    assert row["refused_for_spawn"] is False
    assert row["last_refused_at"] is None


def test_the_sources_own_names_put_back_by_the_platform_are_not_reported(tmp_path):
    """The last step of a run on a source removes every source name and puts
    the platform's own back from the baseline. None of that came from `.env`,
    so none of it is on the list."""
    mod = _load_on_source()
    env_file = tmp_path / ".env"
    env_file.write_text('CANARY="kept"\n')

    env = mod.build_execution_env(env_file=env_file)
    assert env["TRINITY_MODEL_SOURCE_API_KEY"] == "platform-key-4e1d"
    assert mod.refused_at_spawn() == {}
    assert not any(row["refused_for_spawn"] for row in mod.env_drift_report(env_file))


def test_the_sources_family_counts_against_the_cap_and_its_exact_names_are_kept(tmp_path):
    mod = _load_on_source()
    cap = mod.REFUSED_FAMILY_NAMES_MAX
    env_file = tmp_path / ".env"
    env_file.write_text(
        "".join(f'OPENCODE_PROVIDER_JUNK{i}_BASE_URL="x"\n' for i in range(cap * 3))
        + f'OPENROUTER_API_KEY="{_SECRET}"\nOPENCODE_OLLAMA_BASE_URL="{_SECRET}"\n'
    )
    mod.build_execution_env(env_file=env_file)

    recorded = mod.refused_at_spawn()
    assert len([n for n in recorded if n.startswith("OPENCODE_PROVIDER_")]) == cap
    assert {"OPENROUTER_API_KEY", "OPENCODE_OLLAMA_BASE_URL"} <= set(recorded)
    assert mod.refused_names_truncated() is True


def test_a_crafted_name_the_source_refuses_is_logged_in_the_shown_form(tmp_path, caplog):
    mod = _load_on_source()
    name = "OPENCODE_PROVIDER_\x1b[31mRED\x1b[0m_BASE_URL"
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="{_SECRET}"\n', encoding="utf-8")
    caplog.set_level(logging.DEBUG)
    mod.build_execution_env(env_file=env_file)

    assert mod.display_env_name(name) in mod.refused_at_spawn()
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "\x1b" not in logged
    assert mod.display_env_name(name) in logged


# ---------------------------------------------------------------------------
# Crafted names cannot break or spoof the surface
# ---------------------------------------------------------------------------

_CRAFTED = (
    "OPENCODE_\x1b[31mRED\x1b[0m",                 # terminal escape
    "OPENCODE_X\x07\x08\x7f",                       # bell, backspace, delete
    "OPENCODE_\u202eLRU_ESAB_CIPORHTNA",            # right-to-left override
    "OPENCODE_ANTHROPIC\u200bBASE_URL",              # zero-width space
    "OPENCODE_<script>alert(1)</script>",          # markup
    "OPENCODE_A, ANTHROPIC_BASE_URL",              # reads as two names
    'OPENCODE_A" onmouseover "x',                    # attribute break-out
    "OPENCODE_" + "A" * 10_000,                      # very long, plain characters
    "OPENCODE_" + "\u00e9" * 5_000,                  # very long, all escaped
)


@pytest.mark.parametrize("name", _CRAFTED)
def test_a_crafted_name_cannot_break_or_spoof_the_report(tmp_path, caplog, name):
    mod = _load("opencode")
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="{_SECRET}"\n', encoding="utf-8")
    caplog.set_level(logging.DEBUG)
    mod.build_execution_env(env_file=env_file)

    shown = mod.display_env_name(name)
    assert _SHOWN.fullmatch(shown), shown
    assert len(shown) <= mod.REFUSED_NAME_MAX_LEN + len("...[00000 chars]")
    # never a plain variable name, so it cannot read as one
    assert not _PLAIN.fullmatch(shown)

    report = mod.env_drift_report(env_file)
    for row in report:
        assert _SHOWN.fullmatch(row["key"]), row["key"]
    assert shown in {row["key"] for row in report}
    assert "ANTHROPIC_BASE_URL" not in {row["key"] for row in report}
    assert all(_SHOWN.fullmatch(n) for n in mod.refused_env_names(env_file))

    # the agent log carries the shown form, never the raw characters (read
    # from the records: `caplog.text` strips terminal escapes itself)
    logged = "\n".join(record.getMessage() for record in caplog.records)
    for raw in ("\x1b", "\x07", "\u202e", "\u200b", "<script>", '"'):
        if raw in name:
            assert raw not in logged
    assert max(len(record.getMessage()) for record in caplog.records) < 1_000


@pytest.mark.parametrize("name", ["ANTHROPIC_BASE_URL", "OPENCODE_CONFIG", "_A", "a_b"])
def test_a_plain_name_is_shown_as_written(name):
    assert _load("opencode").display_env_name(name) == name


# ---------------------------------------------------------------------------
# A later refusal reaches the owner without another change here
# ---------------------------------------------------------------------------

def test_every_branch_that_leaves_a_dotenv_name_out_records_it():
    """Every `continue` in `build_execution_env`'s loop over `.env` is in a
    branch that calls `_note_refused` first, so any branch added there reaches
    the owner by construction."""
    import ast

    tree = ast.parse(_MODULE.read_text())
    build = next(n for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name == "build_execution_env")
    loop = next(n for n in ast.walk(build)
                if isinstance(n, ast.For) and isinstance(n.iter, ast.Call)
                and getattr(n.iter.func, "attr", "") == "items"
                and getattr(n.iter.func.value, "id", "") == "file_env")
    branches = [n for n in ast.walk(loop) if isinstance(n, ast.If)
                and any(isinstance(s, ast.Continue) for s in n.body)]
    assert len(branches) >= 4
    for branch in branches:
        calls = {getattr(c.func, "id", None) for c in ast.walk(ast.Module(body=branch.body, type_ignores=[]))
                 if isinstance(c, ast.Call)}
        assert "_note_refused" in calls, ast.get_source_segment(_MODULE.read_text(), branch.test)


# ---------------------------------------------------------------------------
# The agent server's status route and the backend's owner route
# ---------------------------------------------------------------------------

def test_agent_status_route_says_when_the_record_is_incomplete(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agent_server.routers import credentials as cred_router

    app = FastAPI()
    app.include_router(cred_router.router)
    client = TestClient(app)
    monkeypatch.setattr(cred_router, "env_drift_report", lambda env_file: [])

    monkeypatch.setattr(cred_router, "refused_names_truncated", lambda: True)
    assert client.get("/api/credentials/status").json()["refused_names_truncated"] is True

    # off OpenCode the payload is as before
    monkeypatch.setattr(cred_router, "refused_names_truncated", lambda: None)
    assert "refused_names_truncated" not in client.get("/api/credentials/status").json()


def _admin():
    caller = MagicMock()
    caller.agent_name = None
    caller.connector_agent = None
    caller.mcp_scope = None
    caller.role = "admin"
    caller.username = "admin"
    return caller


def _agent_answers(monkeypatch, mod, payload):
    monkeypatch.setattr(mod, "get_agent_container", lambda name: MagicMock())
    status = MagicMock()
    status.status = "running"
    monkeypatch.setattr(mod, "get_agent_status_from_container", lambda c: status)
    monkeypatch.setattr(mod, "reject_agent_principal", lambda user: None)

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    class _Client:
        async def get(self, *a, **kw):
            return _Resp()

    @asynccontextmanager
    async def fake_client(agent_name, **kw):
        yield _Client()

    monkeypatch.setattr(mod, "agent_httpx_client", fake_client)


_AGENT_PAYLOAD = {
    "agent_name": "agent-a",
    "credential_count": 1,
    "env_drift": [{"key": "OPENCODE_CONFIG", "in_file": False, "in_process_env": False,
                   "equal": False, "suppressed_for_spawn": False,
                   "refused_for_spawn": True, "last_refused_at": "2026-12-19T00:00:00Z"}],
    "refused_names_truncated": True,
}


def test_the_owner_route_carries_the_refusals(monkeypatch):
    import asyncio
    import routers.credentials as mod

    _agent_answers(monkeypatch, mod, dict(_AGENT_PAYLOAD))
    body = asyncio.run(mod.get_agent_env_drift(agent_name="agent-a", current_user=_admin()))
    assert body["env_drift"] == _AGENT_PAYLOAD["env_drift"]
    assert body["refused_names_truncated"] is True


def test_the_owner_route_is_unchanged_for_an_agent_that_reports_no_record(monkeypatch):
    import asyncio
    import routers.credentials as mod

    payload = {k: v for k, v in _AGENT_PAYLOAD.items() if k != "refused_names_truncated"}
    _agent_answers(monkeypatch, mod, payload)
    body = asyncio.run(mod.get_agent_env_drift(agent_name="agent-a", current_user=_admin()))
    assert set(body) == {"agent_name", "env_drift"}


def test_the_coarse_status_route_names_nothing_about_refusals(monkeypatch):
    """`/credentials/status` is on the looser read gate and names nothing in
    `.env`; it drops the refusal flag with the drift."""
    import asyncio
    import routers.credentials as mod

    _agent_answers(monkeypatch, mod, dict(_AGENT_PAYLOAD))
    body = asyncio.run(mod.get_agent_credentials_status(agent_name="agent-a", current_user=_admin()))
    assert "env_drift" not in body
    assert "refused_names_truncated" not in body


@pytest.mark.parametrize("sent", ["true", "false", "", 0, 1, None, [], {}, "yes"])
def test_the_owner_route_never_passes_on_a_flag_that_is_not_a_boolean(monkeypatch, sent):
    """The flag comes from the agent server. The owner route always answers a
    boolean, and only the agent's own `false` reads as a complete list."""
    import asyncio
    import routers.credentials as mod

    _agent_answers(monkeypatch, mod, {**_AGENT_PAYLOAD, "refused_names_truncated": sent})
    body = asyncio.run(mod.get_agent_env_drift(agent_name="agent-a", current_user=_admin()))
    assert body["refused_names_truncated"] is True


def test_the_owner_route_reports_a_complete_list_only_on_false(monkeypatch):
    import asyncio
    import routers.credentials as mod

    _agent_answers(monkeypatch, mod, {**_AGENT_PAYLOAD, "refused_names_truncated": False})
    body = asyncio.run(mod.get_agent_env_drift(agent_name="agent-a", current_user=_admin()))
    assert body["refused_names_truncated"] is False


# ---------------------------------------------------------------------------
# Who reaches the owner route: the real router and gates over a temp schema
# (`db_harness`), as trinity-enterprise#719's route tests drive them
# ---------------------------------------------------------------------------

_TESTS_DIR = str(_ROOT / "tests")
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from db_harness import db_backend, run, seed_agent, seed_user  # noqa: E402,F401

_GATE_OWNER = "ent1385-owner"
_GATE_SHARED = "ent1385-shared"
_GATE_AGENT = "ent1385-agent"
_GATE_MISSING = "ent1385-missing"
_SHARED_EMAIL = "shared-user@example.com"


def _principal(**kw):
    from models import User

    base = dict(id=1, username=_GATE_OWNER, email="owner@example.com", role="admin",
                mcp_scope=None)
    base.update(kw)
    return User(**base)


_GATE_PRINCIPALS = {
    # the owner, an admin: the worst case, every owner predicate says yes for
    # the role alone, and an agent key carries that role
    "owner_session": lambda: _principal(),
    "shared_user_session": lambda: _principal(
        id=2, username=_GATE_SHARED, email=_SHARED_EMAIL, role="creator"),
    "own_agent_key": lambda: _principal(
        mcp_scope="agent", agent_name=_GATE_AGENT, mcp_key_id="key-ent1385"),
    "connector_key": lambda: _principal(
        mcp_scope="connector", connector_agent=_GATE_AGENT),
}


@pytest.fixture
def gate(db_backend, monkeypatch):  # noqa: F811 (the db_harness fixture)
    import routers.credentials as mod
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    seed_user(1, _GATE_OWNER, role="admin")
    seed_user(2, _GATE_SHARED, role="creator")
    seed_agent(_GATE_AGENT, owner_id=1)
    run("UPDATE users SET email = :e WHERE id = 2", e=_SHARED_EMAIL)
    run(
        "INSERT INTO agent_sharing (agent_name, shared_with_email, shared_by_id, created_at) "
        "VALUES (:a, :e, 1, :n)",
        a=_GATE_AGENT, e=_SHARED_EMAIL, n="2026-01-01T00:00:00Z",
    )
    # The gates as the router holds them: another test in this process may
    # have imported a second copy of `dependencies` after the router.
    gates = mod.require_person.__globals__
    db = gates["db"]
    # the share is real: without the owner gate this user would get through
    assert db.can_user_access_agent(_GATE_SHARED, _GATE_AGENT) is True
    assert db.can_user_share_agent(_GATE_SHARED, _GATE_AGENT) is False

    reached = []
    monkeypatch.setattr(mod, "get_agent_container", lambda name: MagicMock())
    monkeypatch.setattr(mod, "get_agent_status_from_container",
                        lambda c: MagicMock(status="running"))

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return dict(_AGENT_PAYLOAD)

    class _Client:
        async def get(self, url, **kw):
            reached.append(url)
            return _Resp()

    @asynccontextmanager
    async def fake_client(agent_name, **kw):
        yield _Client()

    monkeypatch.setattr(mod, "agent_httpx_client", fake_client)

    app = FastAPI()
    app.include_router(mod.router)
    holder = {}
    app.dependency_overrides[mod.get_current_user] = lambda: holder["principal"]
    client = TestClient(app)

    def get(principal_id, agent=_GATE_AGENT):
        holder["principal"] = _GATE_PRINCIPALS[principal_id]()
        return client.get(f"/api/agents/{agent}/credentials/env-drift")

    yield type("Gate", (), {"get": staticmethod(get), "reached": reached,
                            "human_only": gates["HUMAN_ONLY_DETAIL"]})
    app.dependency_overrides.clear()


def test_the_owner_reads_the_refusals_through_the_route(gate):
    r = gate.get("owner_session")
    assert r.status_code == 200, r.text
    assert r.json()["refused_names_truncated"] is True
    assert r.json()["env_drift"] == _AGENT_PAYLOAD["env_drift"]
    assert len(gate.reached) == 1


def test_a_user_the_agent_is_shared_with_gets_the_uniform_404(gate):
    """Shared, so the looser read gate would let this user in; the owner gate
    answers exactly as it does for an agent that does not exist, and the agent
    server is never asked."""
    shared = gate.get("shared_user_session")
    missing = gate.get("shared_user_session", agent=_GATE_MISSING)
    assert shared.status_code == missing.status_code == 404
    assert shared.json() == missing.json() == {"detail": "Agent not found"}
    assert gate.reached == []


@pytest.mark.parametrize("principal_id", ["own_agent_key", "connector_key"])
def test_the_agents_own_key_and_a_connector_key_are_refused(gate, principal_id):
    for agent in (_GATE_AGENT, _GATE_MISSING):
        r = gate.get(principal_id, agent=agent)
        assert r.status_code == 403, (agent, r.text)
        assert r.json()["detail"] == gate.human_only
    assert gate.reached == []
