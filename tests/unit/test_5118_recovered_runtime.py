"""A recovered agent comes back on the runtime it had (#5118).

An agent created with `runtime: gemini-cli` on the request, then deleted,
recovered and started, came back as a Claude Code agent with no model. The
runtime was kept only in the container, which a delete removes, and the rebuild
read it from a `template.yaml` that never named it.

The tests drive the real registration, delete, rebuild and start code on a real
database. Docker and the workspace volume are replaced.
"""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import logging
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from services import agent_runtime_record as record

pytestmark = pytest.mark.unit

GEMINI = ("gemini-cli", "gemini-3-flash")
ASSUMED = record.RUNTIME_ASSUMED_LABEL


def _container(runtime="gemini-cli", model="gemini-3-flash", **labels):
    tags = {"trinity.agent-runtime": runtime, **labels} if runtime else dict(labels)
    return SimpleNamespace(
        labels=tags, status="created",
        attrs={"Config": {"Env": ["GEMINI_API_KEY=secret", f"AGENT_RUNTIME_MODEL={model}"]}})


@pytest.fixture()
def ops(tmp_path, monkeypatch):
    db_file = tmp_path / "trinity-5118.db"
    monkeypatch.setenv("TRINITY_DB_PATH", str(db_file))
    import db.connection as conn_mod
    monkeypatch.setattr(conn_mod, "DB_PATH", str(db_file))
    from db.engine import get_engine
    from db.tables import agent_ownership, mcp_api_keys, metadata
    from sqlalchemy import insert
    metadata.create_all(get_engine(), tables=[agent_ownership, mcp_api_keys])
    with get_engine().begin() as conn:
        for name in ("a1", "a2"):
            conn.execute(insert(agent_ownership).values(agent_name=name, owner_id=1))
    from db.agents import AgentOperations
    return AgentOperations.__new__(AgentOperations)


def _db(ops):
    """The real runtime accessors; every other read is a stand-in."""
    db = MagicMock()
    for name in ("get_recorded_runtime", "set_recorded_runtime",
                 "list_agents_without_recorded_runtime",
                 "delete_agent_ownership", "recover_agent_ownership"):
        setattr(db, name, getattr(ops, name))
    db.get_agent_owner.return_value = {"owner_username": "bob"}
    db.get_resource_limits.return_value = {}
    db.get_git_config.return_value = None
    db.create_agent_mcp_api_key.return_value = None
    db.get_volume_base_name.side_effect = lambda n: n
    db.grant_default_permissions.return_value = 0
    return db


def _create(ops, monkeypatch, runtime, model):
    """The real registration step of a create request."""
    from services import agent_model_seed
    from services.agent_service import crud
    monkeypatch.setattr(agent_model_seed, "new_agent_model", lambda *a: None)
    monkeypatch.setattr(crud, "db", _db(ops))
    monkeypatch.setattr(crud, "get_agent_default_require_email", lambda: True)
    config = SimpleNamespace(name="a1", runtime=runtime, runtime_model=model,
                             ephemeral=None, display_label=None)
    crud._register_agent(config, SimpleNamespace(agent_name=None, username="bob", id=1),
                         {}, None, None, declared_model=None)


def _rebuild(ops, monkeypatch, template, *, built=None, real_auth_env=False):
    """The real rebuild; returns the container it asked Docker for. ``built``
    receives what Docker was asked for; ``real_auth_env`` runs the real
    `_apply_persisted_auth_env` over a database with nothing set."""
    from services.agent_service import lifecycle as lc
    built = {} if built is None else built

    async def _provision(name, **kw):
        built.update(kw)
        return SimpleNamespace(labels=kw["labels"], status="created", attrs={})

    monkeypatch.setattr(lc, "_provision_folders_and_run_agent_container", _provision)
    monkeypatch.setattr(lc, "_read_template_yaml_from_volume", AsyncMock(return_value=template))
    if not real_auth_env:
        monkeypatch.setattr(lc, "_apply_persisted_auth_env", Mock())
    monkeypatch.setattr(lc, "_git_token_coverage", AsyncMock(return_value=False))
    monkeypatch.setattr(lc, "validate_base_image", Mock())
    monkeypatch.setattr(lc, "get_next_available_port", Mock(return_value=2245))
    monkeypatch.setattr(lc, "get_agent_full_capabilities", Mock(return_value=False))
    monkeypatch.setattr(lc, "get_agent_default_resources",
                        Mock(return_value={"cpu": "2", "memory": "4g"}))
    db = _db(ops)
    if real_auth_env:
        for name in ("get_agent_subscription_id", "get_guardrails_config", "get_agent_github_pat",
                     "get_execution_timeout", "get_stall_limit"):
            getattr(db, name).return_value = None
        db.get_use_platform_api_key.return_value = False
    monkeypatch.setattr(lc, "db", db)
    asyncio.run(lc.recreate_missing_container("a1"))
    env, labels = built["env_vars"], built["labels"]
    assert env["AGENT_RUNTIME"] == labels["trinity.agent-runtime"]
    return env["AGENT_RUNTIME"], env["AGENT_RUNTIME_MODEL"], labels.get(ASSUMED)


def _delete_and_recover(ops):
    assert ops.delete_agent_ownership("a1") is True
    assert ops.recover_agent_ownership("a1") is True


# --------------------------------------------------------------------------- #
# The reported sequence
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("template", [
    {},                                          # no template at all
    {"name": "Test Echo Agent"},                 # a template that names no runtime
    {"runtime": {"type": "codex"}},              # the file was edited since
], ids=["from-scratch", "template-without-runtime", "template-edited-since"])
def test_a_runtime_named_on_the_create_request_survives_delete_and_recover(
        ops, monkeypatch, template):
    _create(ops, monkeypatch, *GEMINI)
    _delete_and_recover(ops)
    assert _rebuild(ops, monkeypatch, template) == (*GEMINI, None)


def test_a_claude_code_agent_is_on_record_too_and_is_not_called_assumed(ops, monkeypatch):
    _create(ops, monkeypatch, None, None)
    _delete_and_recover(ops)
    assert _rebuild(ops, monkeypatch, {}) == ("claude-code", "", None)


def test_a_failed_record_does_not_fail_the_create(ops, monkeypatch):
    monkeypatch.setattr(record, "record_created", Mock(side_effect=RuntimeError("db")))
    _create(ops, monkeypatch, *GEMINI)
    assert ops.get_recorded_runtime("a1") is None


# --------------------------------------------------------------------------- #
# Nothing on record
# --------------------------------------------------------------------------- #
def test_with_nothing_on_record_the_template_still_says(ops, monkeypatch):
    template = {"runtime": {"type": "Codex", "model": "gpt-5.6-sol"}}
    assert _rebuild(ops, monkeypatch, template) == ("codex", "gpt-5.6-sol", None)


def test_with_nothing_to_go_on_the_container_is_marked_as_assumed(ops, monkeypatch):
    assert _rebuild(ops, monkeypatch, {"name": "x"}) == ("claude-code", "", "true")


def test_an_unreadable_record_falls_back_to_the_template():
    broken = SimpleNamespace(get_recorded_runtime=Mock(side_effect=RuntimeError("db down")))
    found = record.runtime_for_rebuild("a1", {"runtime": "codex"}, db_ops=broken)
    assert found == ("codex", "", False)


@pytest.mark.parametrize("assumed", [True, False])
def test_the_start_answer_names_an_assumed_runtime(monkeypatch, assumed, caplog):
    """Through the real start and the real route: the route rebuilds the answer
    from a list of keys, so a field added only to the service never arrives."""
    from routers import agents as router
    from services.agent_service import lifecycle as lc

    labels = {ASSUMED: "true"} if assumed else {}
    container = SimpleNamespace(labels=labels, status="running", attrs={})
    db = MagicMock()
    db.get_read_only_mode.return_value = {"enabled": False}
    monkeypatch.setattr(lc, "db", db)
    monkeypatch.setattr(lc, "get_agent_container", lambda name: None)
    monkeypatch.setattr(lc, "recreate_missing_container", AsyncMock(return_value=container))
    for name in ("container_reload", "container_start", "remove_read_only_hooks"):
        monkeypatch.setattr(lc, name, AsyncMock(return_value={"success": True}))
    monkeypatch.setattr(lc, "_git_token_coverage", AsyncMock(return_value=False))
    monkeypatch.setattr(lc, "check_shared_folder_mounts_match", AsyncMock(return_value=True))
    for name in ("check_agent_mcp_key_matches", "check_public_folder_mount_matches",
                 "check_api_key_env_matches", "check_github_pat_env_matches",
                 "check_resource_limits_match", "check_full_capabilities_match",
                 "check_guardrails_env_matches", "check_agent_auth_token_env_matches",
                 "check_pull_mode_env_matches"):
        monkeypatch.setattr(lc, name, lambda *a, **k: True)

    monkeypatch.setattr(router, "start_agent_internal", lc.start_agent_internal)
    monkeypatch.setattr(router, "enforce_agent_spawn_scope", lambda *a, **k: None)
    monkeypatch.setattr(router.platform_audit_service, "log", AsyncMock())
    monkeypatch.setattr(router, "manager", None)
    monkeypatch.setattr(router, "filtered_manager", None)
    with caplog.at_level(logging.WARNING):
        answer = asyncio.run(router.start_agent_endpoint(
            "a1", SimpleNamespace(client=None, scope={"path": "/x"}),
            SimpleNamespace(mcp_scope=None, agent_name=None, username="bob")))

    # The start logs it itself, so a caller that answers nobody leaves it too.
    assert ("[#5118]" in caplog.text and "not on record" in caplog.text) is assumed

    assert answer["runtime_assumed"] is assumed
    assert ("not on record" in answer["message"]) is assumed
    assert answer["message"].startswith("Agent a1 started")


# --------------------------------------------------------------------------- #
# Every way an agent is started says so, not one route
# --------------------------------------------------------------------------- #
def _starts(assumed):
    return AsyncMock(return_value={"message": "Agent a1 started", "runtime_assumed": assumed})


def _running():
    return SimpleNamespace(labels={}, status="running", attrs={})


@pytest.mark.parametrize("assumed", [True, False])
def test_a_system_restart_names_the_members_started_on_an_assumed_runtime(monkeypatch, assumed):
    from routers import agents as agents_router, systems
    from services import docker_service

    monkeypatch.setattr(agents_router, "get_accessible_agents",
                        lambda user: [{"name": "a1", "status": "running"}])
    monkeypatch.setattr(agents_router, "start_agent_internal", _starts(assumed))
    monkeypatch.setattr(docker_service, "get_agent_container", lambda name: _running())
    monkeypatch.setattr(systems, "container_stop", AsyncMock())
    monkeypatch.setattr(systems, "system_member_names", lambda system, names: names)
    monkeypatch.setattr(systems, "reject_agent_principal", lambda user: None)
    answer = asyncio.run(systems.restart_system("s", SimpleNamespace(client=None), SimpleNamespace(username="bob")))
    assert answer["restarted"] == ["a1"]
    assert answer["runtime_assumed"] == (["a1"] if assumed else [])


@pytest.mark.parametrize("answer, said", [({"runtime_assumed": True}, True), ({"runtime_assumed": False}, False),
                                           ({"runtime_assumed": "yes"}, False), ({}, False), (None, False)])
def test_only_a_start_that_says_so_carries_the_notice(answer, said):
    assert (record.notice_from(answer, "a1") is not None) is said


@pytest.mark.parametrize("labels, assumed", [({ASSUMED: "true"}, True), ({}, False), ({ASSUMED: "false"}, False)])
def test_the_agent_page_reads_the_mark_from_the_container(labels, assumed):
    """However the agent was started, its status says the runtime is a guess."""
    from services import docker_service
    container = SimpleNamespace(name="agent-a1", status="running", id="c1", attrs={},
                                labels={"trinity.agent-name": "a1", **labels})
    assert docker_service.get_agent_status_from_container(container).runtime_assumed is assumed


# --------------------------------------------------------------------------- #
# Agents created before the columns
# --------------------------------------------------------------------------- #
def test_delete_records_the_runtime_before_the_container_goes(ops, monkeypatch):
    """An agent deleted before any boot fill reached it."""
    from routers import agents as router

    container, order = _container(), []
    db = _db(ops)
    db.is_system_agent.return_value = False
    db.get_agent_ephemeral_info.return_value = None
    db.can_user_delete_agent.return_value = True

    async def _remove(c):
        order.append(("removed", ops.get_recorded_runtime("a1")))

    monkeypatch.setattr(router, "db", db)
    monkeypatch.setattr(router, "get_agent_container", lambda name: container)
    monkeypatch.setattr(router, "container_stop", AsyncMock())
    monkeypatch.setattr(router, "container_remove", _remove)
    monkeypatch.setattr(router, "enforce_agent_spawn_scope", lambda *a, **k: None)
    monkeypatch.setattr(router.platform_audit_service, "log", AsyncMock())
    monkeypatch.setattr(router, "manager", None)
    monkeypatch.setattr(router, "filtered_manager", None)
    asyncio.run(router.delete_agent_endpoint(
        "a1", SimpleNamespace(client=None, scope={"path": "/x"}, headers={}, state=SimpleNamespace()),
        SimpleNamespace(mcp_scope=None, agent_name=None, username="bob", email="b@example.com",
                        id=1, role="admin")))

    assert order == [("removed", GEMINI)]
    assert ops.recover_agent_ownership("a1") is True
    assert _rebuild(ops, monkeypatch, {}) == (*GEMINI, None)


def test_a_failed_record_does_not_stop_a_delete():
    broken = SimpleNamespace(set_recorded_runtime=Mock(side_effect=RuntimeError("db")))
    assert record.record_from_container("a1", _container(), db_ops=broken) is False


def test_the_boot_fill_records_blank_agents_and_leaves_the_rest(ops):
    ops.set_recorded_runtime("a2", "codex", "gpt-5.6-sol")
    read = Mock(return_value=_container())
    counts = asyncio.run(record.fill_blank_runtimes(db_ops=ops, read_container=read))
    assert counts == {"blank": 1, "filled": 1, "unknown": 0, "failed": 0}
    read.assert_called_once_with("a1")
    assert ops.get_recorded_runtime("a1") == GEMINI
    assert ops.get_recorded_runtime("a2") == ("codex", "gpt-5.6-sol")


def test_boot_schedules_the_fill():
    """Read from the source: importing main costs Docker side effects."""
    tree = ast.parse((_BACKEND / "main.py").read_text())
    phase = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)
                 and n.name == "_run_startup_recovery")
    calls = [ast.unparse(n.func) for n in ast.walk(phase) if isinstance(n, ast.Call)]
    assert "_agent_runtime_record_boot.schedule_boot_fill" in calls


def test_the_scheduler_runs_the_fill(monkeypatch):
    ran = []

    async def _fill():
        ran.append(True)

    monkeypatch.setattr(record, "_BOOT_DELAY_S", 0)
    monkeypatch.setattr(record, "fill_blank_runtimes", _fill)

    async def _boot():
        record.schedule_boot_fill()
        await record._boot_task

    asyncio.run(_boot())
    assert ran == [True]


def test_the_boot_fill_keeps_a_value_written_while_it_was_reading(ops):
    """Another writer (a create, a delete, another worker) got there first."""
    def _read(name):
        ops.set_recorded_runtime(name, "codex", "gpt-5.6-sol")
        return _container()

    counts = asyncio.run(record.fill_blank_runtimes(db_ops=ops, read_container=_read))
    assert (counts["blank"], counts["filled"]) == (2, 0)
    assert ops.get_recorded_runtime("a1") == ("codex", "gpt-5.6-sol")


def test_one_unreadable_container_does_not_stop_the_fill(ops):
    def _read(name):
        if name == "a1":
            raise RuntimeError("docker")
        return _container()

    counts = asyncio.run(record.fill_blank_runtimes(db_ops=ops, read_container=_read))
    assert counts == {"blank": 2, "filled": 1, "unknown": 0, "failed": 1}


@pytest.mark.parametrize("container", [
    None,
    _container(runtime=None),
    _container(runtime="claude-code", model="", **{ASSUMED: "true"}),
], ids=["no-container", "no-label", "assumed"])
def test_a_runtime_that_is_not_known_is_never_recorded(ops, container):
    """An assumed runtime on record would make the next rebuild call the guess
    a fact."""
    counts = asyncio.run(
        record.fill_blank_runtimes(db_ops=ops, read_container=lambda n: container))
    assert counts["unknown"] == 2 and counts["filled"] == 0
    assert record.record_from_container("a1", container, db_ops=ops) is False
    assert ops.get_recorded_runtime("a1") is None


def test_a_fill_that_lost_the_race_keeps_the_first_value(ops):
    assert ops.set_recorded_runtime("a1", *GEMINI, only_if_blank=True) is True
    assert ops.set_recorded_runtime("a1", "codex", "", only_if_blank=True) is False
    assert ops.get_recorded_runtime("a1") == GEMINI


# --------------------------------------------------------------------------- #
# Both migration tracks
# --------------------------------------------------------------------------- #
def test_the_sqlite_migration_adds_two_nullable_columns(tmp_path):
    from db.migrations import MIGRATIONS, _migrate_agent_ownership_runtime
    assert ("agent_ownership_runtime", _migrate_agent_ownership_runtime) in MIGRATIONS
    conn = sqlite3.connect(tmp_path / "old.db")
    cur = conn.cursor()
    cur.execute("CREATE TABLE agent_ownership (agent_name TEXT PRIMARY KEY)")
    cur.execute("INSERT INTO agent_ownership VALUES ('a')")
    _migrate_agent_ownership_runtime(cur, conn)
    _migrate_agent_ownership_runtime(cur, conn)  # idempotent
    assert cur.execute("SELECT runtime, runtime_model FROM agent_ownership").fetchone() == (None, None)


def test_the_alembic_revision_chains_on_the_previous_head():
    path = _BACKEND / "migrations" / "versions" / "0132_agent_ownership_runtime.py"
    spec = importlib.util.spec_from_file_location("rev0128", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.down_revision == "0131_git_config_via_token_provider"
    assert mod._COLUMNS == ("runtime", "runtime_model")


# --------------------------------------------------------------------------- #
# The recovered agent can answer: it has the key create gave it
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("runtime, key, expected", [
    ("gemini-cli", "platform-gemini-key", "platform-gemini-key"),
    ("gemini-cli", "", None),                     # no key configured: none invented
    ("codex", "platform-gemini-key", None),       # another runtime gets no Gemini key
], ids=["gemini", "gemini-no-key", "codex"])
def test_a_recovered_gemini_agent_comes_back_with_the_platform_key(
        ops, monkeypatch, runtime, key, expected):
    """Create gives a Gemini agent the platform key. The rebuild of an agent
    with no container left runs the real auth-env step here, not a stand-in."""
    from services import settings_service
    monkeypatch.setattr(settings_service, "get_gemini_api_key", lambda: key)
    _create(ops, monkeypatch, runtime, "m1")
    _delete_and_recover(ops)
    built = {}
    assert _rebuild(ops, monkeypatch, {}, built=built, real_auth_env=True)[0] == runtime
    assert built["env_vars"].get("GEMINI_API_KEY") == expected


def test_create_and_the_rebuild_write_the_gemini_key_through_one_function(monkeypatch):
    from services import settings_service
    from services.agent_service import crud
    monkeypatch.setattr(settings_service, "get_gemini_api_key", lambda: "k")
    monkeypatch.setenv("OTEL_ENABLED", "0")
    env = {}
    crud._apply_gemini_and_otel_env(SimpleNamespace(runtime="gemini-cli"), env)
    assert env == {"GEMINI_API_KEY": "k"}
    env = {}
    crud._apply_gemini_and_otel_env(SimpleNamespace(runtime="claude-code"), env)
    assert env == {}
