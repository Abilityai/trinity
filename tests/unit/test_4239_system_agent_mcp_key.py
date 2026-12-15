"""System agent with an empty TRINITY_MCP_API_KEY: detect, re-bake, alert (#4239).

`trinity-system` was exempt from the start-time MCP-key drift predicate, the
generic heal refuses it, and the rotation endpoint refuses it, so a system
agent whose container env held `TRINITY_MCP_API_KEY=` had no repair path. Once
it was a pull pilot its pool never started and its turns waited on a queue no
worker read. MCP tools kept working off `.mcp.json`, so nothing looked wrong.

Pinned here:
  * the predicate treats an empty / unrecognised system key as drift, checked
    against an active `scope='system'` row bound to `trinity-system`;
  * the system key is minted system-scoped in ONE insert (no agent-scoped window);
  * a cold start re-bakes it under the regen lock, and superseded keys are
    pruned only when the replacement container carries the new key;
  * a running system agent is still never recreated (#1816 AC2), and a running
    piloted one with a bad key raises the pull-drift alert instead;
  * a pilot recreated with an empty key logs the #3590 warning on the replay path.

Related flow: docs/memory/feature-flows/agent-lifecycle.md
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_BACKEND = str(Path(__file__).resolve().parents[2] / "src" / "backend")
while _BACKEND in sys.path:
    sys.path.remove(_BACKEND)
sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit

SYS = "trinity-system"
MCP_URL = "http://mcp-server:8080/mcp"


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture()
def keys_db(tmp_path, monkeypatch):
    db_file = tmp_path / "trinity-4239.db"
    monkeypatch.setenv("TRINITY_DB_PATH", str(db_file))

    import db.connection as conn_mod
    monkeypatch.setattr(conn_mod, "DB_PATH", str(db_file))

    from db.engine import get_engine
    from db.tables import metadata as m, agent_ownership, users, mcp_api_keys
    m.create_all(get_engine(), tables=[agent_ownership, users, mcp_api_keys])

    from sqlalchemy import insert
    with get_engine().begin() as conn:
        conn.execute(insert(users).values(
            id=1, username="admin", email="admin@example.com", role="admin",
            created_at="t", updated_at="t",
        ))
        conn.execute(insert(agent_ownership).values(
            agent_name=SYS, owner_id=1, created_at="t", is_system=1,
        ))
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    yield str(db_file)


def _mk_key(key_id: str, plaintext: str, *, agent=SYS, scope="system", active=1):
    from sqlalchemy import insert
    from db.engine import get_engine
    from db.tables import mcp_api_keys
    with get_engine().begin() as conn:
        conn.execute(insert(mcp_api_keys).values(
            id=key_id, name=key_id, key_prefix=plaintext[:20],
            key_hash=hashlib.sha256(plaintext.encode()).hexdigest(),
            created_at="2026-01-01T00:00:00Z", usage_count=0,
            is_active=active, user_id=1, agent_name=agent, scope=scope,
        ))


def _rows() -> dict:
    from sqlalchemy import text
    from db.engine import get_engine
    with get_engine().connect() as conn:
        return {r[0]: (r[1], r[2]) for r in conn.execute(
            text("SELECT id, scope, is_active FROM mcp_api_keys"))}


def _container(env: dict, status: str = "exited"):
    return SimpleNamespace(
        status=status, id="c0ffee",
        attrs={"Config": {"Env": [f"{k}={v}" for k, v in env.items()]}},
    )


@contextlib.contextmanager
def _lock(held: bool):
    yield held


# --------------------------------------------------------------------------- #
# 1. Detect — the predicate no longer exempts the system agent
# --------------------------------------------------------------------------- #
class TestPredicate:
    def _check(self, env):
        from services.agent_service.helpers import check_agent_mcp_key_matches
        return check_agent_mcp_key_matches(_container(env), SYS)

    def test_empty_key_is_drift(self, keys_db):
        _mk_key("k1", "trinity_mcp_live_system_key")
        assert self._check({"TRINITY_MCP_API_KEY": "", "TRINITY_MCP_URL": MCP_URL}) is False

    def test_missing_url_is_drift(self, keys_db):
        _mk_key("k1", "trinity_mcp_live_system_key")
        assert self._check({"TRINITY_MCP_API_KEY": "trinity_mcp_live_system_key"}) is False

    def test_active_system_row_matches(self, keys_db):
        _mk_key("k1", "trinity_mcp_live_system_key")
        assert self._check({"TRINITY_MCP_API_KEY": "trinity_mcp_live_system_key",
                            "TRINITY_MCP_URL": MCP_URL}) is True

    def test_inactive_system_row_is_drift(self, keys_db):
        _mk_key("k1", "trinity_mcp_live_system_key", active=0)
        assert self._check({"TRINITY_MCP_API_KEY": "trinity_mcp_live_system_key",
                            "TRINITY_MCP_URL": MCP_URL}) is False

    def test_agent_scoped_row_is_drift_for_the_system_agent(self, keys_db):
        _mk_key("k1", "trinity_mcp_downgraded_key", scope="agent")
        assert self._check({"TRINITY_MCP_API_KEY": "trinity_mcp_downgraded_key",
                            "TRINITY_MCP_URL": MCP_URL}) is False

    def test_system_row_bound_to_another_name_is_drift(self, keys_db):
        _mk_key("k1", "trinity_mcp_live_system_key", agent="alpha")
        assert self._check({"TRINITY_MCP_API_KEY": "trinity_mcp_live_system_key",
                            "TRINITY_MCP_URL": MCP_URL}) is False


# --------------------------------------------------------------------------- #
# 2. Mint — one insert, already system-scoped
# --------------------------------------------------------------------------- #
def test_system_key_is_minted_system_scoped_in_one_insert(keys_db):
    from database import db

    key = db.create_agent_mcp_api_key(SYS, "admin", "boot", scope="system")
    assert _rows()[key.id] == ("system", 1)


def test_bootstrap_has_no_post_insert_scope_flip():
    import services.system_agent_service as sas
    assert not hasattr(sas.SystemAgentService, "_set_system_scope")


# --------------------------------------------------------------------------- #
# 3. Repair — rebake_system_agent_key
# --------------------------------------------------------------------------- #
def _rebake(monkeypatch, *, held=True, live=True, recreate_raises=None):
    import services.agent_mcp_key_service as svc
    from services.agent_service import lifecycle as lc

    calls = []

    async def _fake_recreate(agent_name, old, owner, **kw):
        calls.append(kw)
        if recreate_raises:
            raise recreate_raises

    new_container = _container({}, status="running")

    async def _fake_live(container, expected):
        return live

    monkeypatch.setattr(svc, "_try_regen_lock", lambda name: _lock(held))
    monkeypatch.setattr(lc, "recreate_container_with_updated_config", _fake_recreate)
    monkeypatch.setattr(svc, "get_agent_container", MagicMock(return_value=new_container))
    monkeypatch.setattr(svc, "_new_key_is_live", _fake_live)
    monkeypatch.setattr(svc.platform_audit_service, "log", AsyncMock())

    result = asyncio.run(svc.rebake_system_agent_key(_container({})))
    return result, calls


def test_rebake_live_bakes_system_key_and_prunes_superseded(keys_db, monkeypatch):
    monkeypatch.delenv("PULL_MODE_PILOT_AGENTS", raising=False)
    _mk_key("old", "trinity_mcp_old_system_key")
    _mk_key("agentkey", "trinity_mcp_unrelated", agent="alpha", scope="agent")

    done, calls = _rebake(monkeypatch)

    assert done is True
    assert len(calls) == 1
    env = calls[0]["env_overrides"]
    assert env["TRINITY_MCP_API_KEY"].startswith("trinity_mcp_")
    assert env["TRINITY_MCP_URL"]
    assert "TRINITY_BACKEND_URL" not in env, "heartbeat gate stays off for a non-pilot"
    assert calls[0]["require_running"] is False
    rows = _rows()
    assert "old" not in rows
    assert "agentkey" in rows, "only trinity-system's system rows are pruned"
    new = [k for k, (scope, _) in rows.items() if k != "agentkey"]
    assert len(new) == 1 and rows[new[0]] == ("system", 1)


def test_rebake_not_live_drops_new_key_and_keeps_old(keys_db, monkeypatch):
    _mk_key("old", "trinity_mcp_old_system_key")
    done, _ = _rebake(monkeypatch, live=False)
    assert done is True
    assert set(_rows()) == {"old"}


def test_rebake_recreate_failure_drops_new_key_and_raises(keys_db, monkeypatch):
    _mk_key("old", "trinity_mcp_old_system_key")
    with pytest.raises(RuntimeError):
        _rebake(monkeypatch, recreate_raises=RuntimeError("docker"))
    assert set(_rows()) == {"old"}


def test_rebake_without_lock_mints_nothing(keys_db, monkeypatch):
    _mk_key("old", "trinity_mcp_old_system_key")
    done, calls = _rebake(monkeypatch, held=False)
    assert done is False
    assert calls == []
    assert set(_rows()) == {"old"}


def test_generic_heal_still_refuses_the_system_agent(keys_db):
    from services.agent_mcp_key_service import heal_agent_mcp_key_env
    assert asyncio.run(heal_agent_mcp_key_env(SYS)) is None
    assert _rows() == {}


# --------------------------------------------------------------------------- #
# 4. start_agent_internal dispatch
# --------------------------------------------------------------------------- #
def _start(monkeypatch, *, status, rebake_result=True, allow_key_mint=True):
    from services.agent_service import lifecycle as lc
    import services.agent_mcp_key_service as svc

    container = _container({}, status=status)
    recreate_calls, rebake_calls, heal_calls = [], [], []

    async def _fake_recreate(agent_name, old, owner, **kw):
        recreate_calls.append(kw)

    async def _fake_rebake(c):
        rebake_calls.append(c)
        return rebake_result

    async def _fake_heal(name):
        heal_calls.append(name)
        return None

    async def _fake_start(c):
        c.status = "running"

    for name in ("check_shared_folder_mounts_match", "check_base_image_matches"):
        monkeypatch.setattr(lc, name, AsyncMock(return_value=True))
    for name in ("check_public_folder_mount_matches", "check_api_key_env_matches",
                 "check_github_pat_env_matches", "check_resource_limits_match",
                 "check_full_capabilities_match", "check_guardrails_env_matches",
                 "check_agent_auth_token_env_matches", "check_pull_mode_env_matches",
                 "check_agent_name_env_matches"):
        monkeypatch.setattr(lc, name, MagicMock(return_value=True))
    monkeypatch.setattr(lc, "check_agent_mcp_key_matches", MagicMock(return_value=False))
    monkeypatch.setattr(lc, "_git_token_coverage", AsyncMock(return_value=None))
    monkeypatch.setattr(lc, "get_agent_container", MagicMock(return_value=container))
    monkeypatch.setattr(lc, "container_reload", AsyncMock())
    monkeypatch.setattr(lc, "container_start", _fake_start)
    monkeypatch.setattr(lc, "recreate_container_with_updated_config", _fake_recreate)
    monkeypatch.setattr(lc, "clear_agent_breakers", MagicMock(), raising=False)
    monkeypatch.setattr(svc, "rebake_system_agent_key", _fake_rebake)
    monkeypatch.setattr(svc, "heal_agent_mcp_key_env", _fake_heal)
    db_mock = MagicMock()
    db_mock.get_agent_owner.return_value = "admin"
    db_mock.get_agent_ephemeral_info.return_value = None
    monkeypatch.setattr(lc, "db", db_mock)
    for name in ("wait_for_agent_ready", "inject_assigned_credentials",
                 "inject_assigned_skills", "inject_read_only_hooks",
                 "remove_read_only_hooks"):
        if hasattr(lc, name):
            target = getattr(lc, name)
            monkeypatch.setattr(
                lc, name,
                AsyncMock(return_value={"status": "stubbed"})
                if asyncio.iscoroutinefunction(target)
                else MagicMock(return_value={"status": "stubbed"}),
            )
    result = asyncio.run(lc.start_agent_internal(SYS, allow_key_mint=allow_key_mint))
    return result, recreate_calls, rebake_calls, heal_calls


def test_cold_start_with_key_drift_rebakes_the_system_key(monkeypatch):
    _, recreate_calls, rebake_calls, heal_calls = _start(monkeypatch, status="exited")
    assert len(rebake_calls) == 1
    assert recreate_calls == [], "the re-bake owns the recreate"
    assert heal_calls == [], "never an agent-scoped mint for the system agent"


def test_cold_start_rebake_skipped_falls_back_to_plain_recreate(monkeypatch):
    _, recreate_calls, rebake_calls, heal_calls = _start(
        monkeypatch, status="exited", rebake_result=False)
    assert len(rebake_calls) == 1
    assert len(recreate_calls) == 1
    assert recreate_calls[0].get("env_overrides") is None
    assert heal_calls == []


def test_running_system_agent_is_never_recreated(monkeypatch):
    result, recreate_calls, rebake_calls, _ = _start(monkeypatch, status="running")
    assert rebake_calls == [] and recreate_calls == []
    assert result.get("recreate_deferred") == "system_agent_running"


def test_running_system_agent_with_key_drift_is_not_refused_for_ops_keys(monkeypatch):
    """Nothing is minted for a running system agent, so an ops-write start
    stays the idempotent no-op it was."""
    result, _, rebake_calls, _ = _start(monkeypatch, status="running", allow_key_mint=False)
    assert rebake_calls == []
    assert result.get("recreate_deferred") == "system_agent_running"


# --------------------------------------------------------------------------- #
# 5. Alert — running piloted system agent with a bad key
# --------------------------------------------------------------------------- #
def _report(monkeypatch, *, key_ok: bool):
    import services.system_agent_service as sas
    monkeypatch.setenv("PULL_MODE_PILOT_AGENTS", SYS)
    container = _container({"TRINITY_PULL_MODE": "true",
                            "TRINITY_BACKEND_URL": "http://backend:8000",
                            "TRINITY_MCP_API_KEY": ""}, status="running")
    monkeypatch.setattr(sas, "check_agent_mcp_key_matches", MagicMock(return_value=key_ok))
    with patch("services.platform_alerts.observe", return_value="filed") as observe, \
         patch("services.platform_alerts.clear", return_value=0) as clear:
        sas.SystemAgentService()._report_pull_mode(container)
    return observe, clear


def test_running_pilot_with_bad_key_raises_pull_drift_alert(monkeypatch):
    observe, clear = _report(monkeypatch, key_ok=False)
    observe.assert_called_once()
    assert observe.call_args.args[:3] == (SYS, "system_agent_pull_drift", SYS)
    assert "TRINITY_MCP_API_KEY" in observe.call_args.kwargs["question"]
    clear.assert_not_called()


def test_running_pilot_with_good_key_clears(monkeypatch):
    observe, clear = _report(monkeypatch, key_ok=True)
    observe.assert_not_called()
    clear.assert_called_once_with(SYS, "system_agent_pull_drift", SYS)


# --------------------------------------------------------------------------- #
# 6. Replay path — empty key is missing
# --------------------------------------------------------------------------- #
def test_replay_warns_when_pilot_key_is_empty(caplog):
    from services.agent_service.lifecycle import _warn_if_pilot_without_key
    caplog.set_level(logging.WARNING)
    _warn_if_pilot_without_key(SYS, {"TRINITY_PULL_MODE": "true", "TRINITY_MCP_API_KEY": ""})
    assert any("TRINITY_MCP_API_KEY" in r.getMessage() for r in caplog.records)


def test_replay_silent_when_pilot_has_key(caplog):
    from services.agent_service.lifecycle import _warn_if_pilot_without_key
    caplog.set_level(logging.WARNING)
    _warn_if_pilot_without_key(SYS, {"TRINITY_PULL_MODE": "true", "TRINITY_MCP_API_KEY": "k"})
    _warn_if_pilot_without_key(SYS, {"TRINITY_MCP_API_KEY": ""})
    assert not caplog.records


def test_rebake_prune_failure_does_not_fail_the_start(keys_db, monkeypatch):
    """The container is already replaced; a bookkeeping error must not 500 it."""
    from database import db
    _mk_key("old", "trinity_mcp_old_system_key")
    monkeypatch.setattr(db, "delete_superseded_agent_keys",
                        MagicMock(side_effect=RuntimeError("db blip")))
    done, calls = _rebake(monkeypatch)
    assert done is True and len(calls) == 1


# --------------------------------------------------------------------------- #
# 7. Status panel — reports the system agent's real key state
# --------------------------------------------------------------------------- #
def _status(monkeypatch, env):
    import services.agent_mcp_key_service as svc
    container = None if env is None else _container(env, status="running")
    monkeypatch.setattr(svc, "get_agent_container", MagicMock(return_value=container))
    return svc.get_agent_mcp_key_status(SYS)


def test_status_good_system_key_is_managed(keys_db, monkeypatch):
    _mk_key("k1", "trinity_mcp_live_system_key")
    st = _status(monkeypatch, {"TRINITY_MCP_API_KEY": "trinity_mcp_live_system_key",
                               "TRINITY_MCP_URL": MCP_URL})
    assert (st.health, st.exists, st.rotatable) == ("exempt", True, False)


def test_status_empty_system_key_is_env_absent(keys_db, monkeypatch):
    _mk_key("k1", "trinity_mcp_live_system_key")
    st = _status(monkeypatch, {"TRINITY_MCP_API_KEY": "", "TRINITY_MCP_URL": MCP_URL})
    assert st.health == "env_absent"
    assert "/api/system-agent/restart" in st.health_detail
    assert st.rotatable is False


def test_status_unrecognised_system_key_is_env_mismatch(keys_db, monkeypatch):
    _mk_key("k1", "trinity_mcp_live_system_key")
    st = _status(monkeypatch, {"TRINITY_MCP_API_KEY": "trinity_mcp_someone_else",
                               "TRINITY_MCP_URL": MCP_URL})
    assert st.health == "env_mismatch"
    assert "/api/system-agent/restart" in st.health_detail


def test_status_no_system_row_is_missing(keys_db, monkeypatch):
    st = _status(monkeypatch, None)
    assert (st.health, st.exists) == ("missing", False)
    assert "/api/system-agent/restart" in st.health_detail
