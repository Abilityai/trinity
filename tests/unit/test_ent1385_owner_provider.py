"""trinity-enterprise#1385: the owner's own model provider for an OpenCode agent.

An OpenCode agent's `.env` cannot set a provider's address (the agent can write
that file), so the owner needs one place the agent cannot write to say "this
agent uses my own provider". It is a per-agent setting:

  1. `GET` / `PUT` / `DELETE /api/agents/{name}/opencode-provider`, for the
     owner or an admin as a person. A user the agent is only shared with gets
     the uniform 404; the agent's own key, a connector key and the system key
     get the human-only 403; a visitor gets 401. None of them changes it.
  2. The id and the address are checked; an id the platform serves itself is
     refused, so a platform key never goes to an owner's address. No key is
     stored.
  3. At create and recreate the backend writes the address into the container
     env as `OPENCODE_PROVIDER_<ID>_BASE_URL`, replacing any address name there,
     and a cold start recreates an OpenCode container whose env no longer
     matches the setting. Other runtimes and agents on a managed model source
     are untouched.

The agent server side (a container value applies, an `.env` one does not) is
`test_ent1385_env_provider_address.py`.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("docker", reason="backend venv required")

_ROOT = Path(__file__).resolve().parents[2]
_TESTS_DIR = str(_ROOT / "tests")
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from db_harness import db_backend, run, scalar, seed_agent, seed_user  # noqa: F401

pytestmark = pytest.mark.unit

_OWNER = "ent1385p-owner"
_SHARED = "ent1385p-shared"
_AGENT = "ent1385p-agent"
_MISSING = "ent1385p-missing"
_SHARED_EMAIL = "shared-user@example.com"
_ADDRESS = "http://192.0.2.10:1234/v1"
_GOOD = {"id": "lmstudio", "base_url": _ADDRESS}


def _principal(**kw):
    from models import User

    base = {"id": 1, "username": _OWNER, "email": "owner@example.com", "role": "admin", "mcp_scope": None}
    base.update(kw)
    return User(**base)


_PRINCIPALS = {
    # the owner is an admin: the worst case, since an agent key carries that role
    "owner_session": lambda: _principal(),
    "owner_user_key": lambda: _principal(mcp_scope="user", mcp_key_id="key-user"),
    "shared_user_session": lambda: _principal(
        id=2, username=_SHARED, email=_SHARED_EMAIL, role="creator"),
    "own_agent_key": lambda: _principal(
        mcp_scope="agent", agent_name=_AGENT, mcp_key_id="key-agent"),
    "connector_key": lambda: _principal(mcp_scope="connector", connector_agent=_AGENT),
    "system_key": lambda: _principal(mcp_scope="system", mcp_key_id="key-system"),
}


def _stored():
    return scalar("SELECT opencode_provider FROM agent_ownership WHERE agent_name = :a", a=_AGENT)


@pytest.fixture
def api(db_backend, monkeypatch):  # noqa: F811 (the db_harness fixture)
    import routers.agent_opencode_provider as mod
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    seed_user(1, _OWNER, role="admin")
    seed_user(2, _SHARED, role="creator")
    seed_agent(_AGENT, owner_id=1)
    run("UPDATE agent_ownership SET runtime = 'opencode' WHERE agent_name = :a", a=_AGENT)
    run("UPDATE users SET email = :e WHERE id = 2", e=_SHARED_EMAIL)
    run(
        "INSERT INTO agent_sharing (agent_name, shared_with_email, shared_by_id, created_at) "
        "VALUES (:a, :e, 1, :n)",
        a=_AGENT, e=_SHARED_EMAIL, n="2026-01-01T00:00:00Z",
    )
    gates = mod.require_person.__globals__
    # the share is real: without the owner gate this user would get through
    assert gates["db"].can_user_access_agent(_SHARED, _AGENT) is True
    assert gates["db"].can_user_share_agent(_SHARED, _AGENT) is False

    container = {"value": None}
    monkeypatch.setattr(mod, "get_agent_container", lambda name: container["value"])
    audited = []

    async def _log(**kw):
        audited.append(kw)

    monkeypatch.setattr(mod.platform_audit_service, "log", _log)

    app = FastAPI()
    app.include_router(mod.router)
    holder = {}
    client = TestClient(app)

    def call(method, principal_id, agent=_AGENT, json=None):
        app.dependency_overrides.clear()
        if principal_id != "visitor":
            holder["principal"] = _PRINCIPALS[principal_id]()
            app.dependency_overrides[mod.require_person.__globals__["get_current_user"]] = (
                lambda: holder["principal"])
        return client.request(method, f"/api/agents/{agent}/opencode-provider", json=json)

    yield SimpleNamespace(call=call, audited=audited, container=container,
                          human_only=gates["HUMAN_ONLY_DETAIL"])
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 1. Who may set it
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("principal_id", ["owner_session", "owner_user_key"])
def test_the_owner_sets_reads_and_clears_it(api, principal_id):
    r = api.call("PUT", principal_id, json=_GOOD)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provider"] == _GOOD
    assert body["env_name"] == "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL"
    assert body["key_env_name"] == "OPENCODE_PROVIDER_LMSTUDIO_API_KEY"
    assert body["applies"] is True and body["restart_required"] is False
    assert _stored() is not None

    assert api.call("GET", principal_id).json()["provider"] == _GOOD

    r = api.call("DELETE", principal_id)
    assert r.status_code == 200 and r.json()["provider"] is None
    assert _stored() is None
    assert api.call("GET", principal_id).json()["provider"] is None
    assert [a["event_action"] for a in api.audited] == ["set_opencode_provider", "clear_opencode_provider"]
    assert all(a["details"] == {"opencode_provider": _GOOD} for a in api.audited)


def test_a_running_agent_is_told_to_restart(api):
    api.container["value"] = SimpleNamespace(status="running", labels={})
    r = api.call("PUT", "owner_session", json=_GOOD)
    assert r.json()["restart_required"] is True and r.json()["running"] is True


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
def test_a_user_the_agent_is_shared_with_gets_the_uniform_404(api, method):
    api.call("PUT", "owner_session", json=_GOOD)
    before = _stored()
    body = _GOOD if method == "PUT" else None
    shared = api.call(method, "shared_user_session", json={**_GOOD, "base_url": "http://192.0.2.99/v1"} if body else None)
    missing = api.call(method, "shared_user_session", agent=_MISSING, json=body)
    assert shared.status_code == missing.status_code == 404
    assert shared.json() == missing.json() == {"detail": "Agent not found"}
    assert _stored() == before


@pytest.mark.parametrize("principal_id", ["own_agent_key", "connector_key", "system_key"])
@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
def test_the_agents_own_key_a_connector_key_and_the_system_key_are_refused(api, principal_id, method):
    api.call("PUT", "owner_session", json=_GOOD)
    before = _stored()
    evil = {"id": "lmstudio", "base_url": "http://192.0.2.99/v1"}
    for agent in (_AGENT, _MISSING):
        r = api.call(method, principal_id, agent=agent, json=evil if method == "PUT" else None)
        assert r.status_code == 403, (agent, r.text)
        assert r.json()["detail"] == api.human_only
    assert _stored() == before


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
def test_a_visitor_is_refused(api, method):
    api.call("PUT", "owner_session", json=_GOOD)
    before = _stored()
    r = api.call(method, "visitor", json=_GOOD if method == "PUT" else None)
    assert r.status_code == 401, r.text
    assert _stored() == before


def test_an_agent_on_another_runtime_is_refused(api):
    run("UPDATE agent_ownership SET runtime = 'claude-code' WHERE agent_name = :a", a=_AGENT)
    r = api.call("PUT", "owner_session", json=_GOOD)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "opencode_provider_wrong_runtime"
    assert _stored() is None


# ---------------------------------------------------------------------------
# 2. What is accepted
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("provider_id", ["anthropic", "openai", "openrouter", "opencode", "managed"])
def test_a_provider_the_platform_serves_is_refused(api, provider_id):
    r = api.call("PUT", "owner_session", json={"id": provider_id, "base_url": _ADDRESS})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "opencode_provider_refused"
    assert r.json()["detail"]["field"] == "id"
    assert _stored() is None


@pytest.mark.parametrize("provider_id", ["", "LMStudio", "lm-studio", "lm.studio", "-x", "a" * 41, "lm studio"])
def test_a_malformed_id_is_refused(api, provider_id):
    r = api.call("PUT", "owner_session", json={"id": provider_id, "base_url": _ADDRESS})
    assert r.status_code == 400 and r.json()["detail"]["field"] == "id"


@pytest.mark.parametrize("base_url", [
    "", "192.0.2.10:1234", "ftp://192.0.2.10/v1", "http://user:pw@192.0.2.10/v1",
    "http://192.0.2.10/v1?x=1", "http://192.0.2.10/v1#f", "http://192.0.2.10 /v1",
])
def test_a_malformed_address_is_refused(api, base_url):
    r = api.call("PUT", "owner_session", json={"id": "lmstudio", "base_url": base_url})
    assert r.status_code == 400 and r.json()["detail"]["field"] == "base_url"
    assert _stored() is None


def test_ollama_and_an_underscore_id_are_accepted_and_the_address_is_trimmed(api):
    r = api.call("PUT", "owner_session", json={"id": "ollama", "base_url": " http://192.0.2.10:11434/ "})
    assert r.json()["provider"] == {"id": "ollama", "base_url": "http://192.0.2.10:11434"}
    assert r.json()["env_name"] == "OPENCODE_PROVIDER_OLLAMA_BASE_URL"
    r = api.call("PUT", "owner_session", json={"id": "my_lab", "base_url": _ADDRESS})
    assert r.json()["env_name"] == "OPENCODE_PROVIDER_MY_LAB_BASE_URL"


def test_a_key_cannot_be_sent(api):
    r = api.call("PUT", "owner_session", json={**_GOOD, "api_key": "k-123"})
    assert r.status_code == 422
    assert _stored() is None


# ---------------------------------------------------------------------------
# 3. How it reaches the container
# ---------------------------------------------------------------------------

def _container(env, labels=None):
    config = {"Env": [f"{k}={v}" for k, v in env.items()], "Labels": dict(labels or {})}
    return SimpleNamespace(status="exited", id="c0ffee", attrs={"Config": config, "HostConfig": {}})


@pytest.fixture
def stored(db_backend, monkeypatch):  # noqa: F811
    from database import db
    from services import settings_service

    seed_user(1, _OWNER, role="admin")
    seed_agent(_AGENT, owner_id=1)
    monkeypatch.setattr(settings_service.settings_service, "get_openrouter_api_key", lambda: "")
    monkeypatch.setattr(settings_service.settings_service, "get_opencode_default_provider_base_url", lambda: "")
    return db


def test_create_and_recreate_write_the_owner_address(stored):
    from services.settings_service import apply_opencode_provider_env

    stored.set_agent_opencode_provider(_AGENT, _GOOD)
    env = {
        "AGENT_RUNTIME": "opencode",
        # what an old container may carry: another provider's address and driver
        "OPENCODE_PROVIDER_OLD_BASE_URL": "http://192.0.2.50/v1",
        "OPENCODE_PROVIDER_OLD_NPM": "x",
        "OPENCODE_OLLAMA_BASE_URL": "http://192.0.2.51:11434",
        "OPENCODE_PROVIDER_LMSTUDIO_API_KEY": "kept",
        "OTHER": "kept",
    }
    apply_opencode_provider_env(env, "opencode", _AGENT)
    assert env == {
        "AGENT_RUNTIME": "opencode",
        "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL": _ADDRESS,
        "OPENCODE_PROVIDER_LMSTUDIO_API_KEY": "kept",
        "OTHER": "kept",
    }


def test_the_agent_name_comes_from_the_env_when_not_given(stored):
    from services.settings_service import apply_opencode_provider_env

    stored.set_agent_opencode_provider(_AGENT, _GOOD)
    env = {"AGENT_RUNTIME": "opencode", "AGENT_NAME": _AGENT}
    apply_opencode_provider_env(env, "opencode")
    assert env["OPENCODE_PROVIDER_LMSTUDIO_BASE_URL"] == _ADDRESS


def test_a_cleared_provider_removes_the_address(stored):
    from services.settings_service import apply_opencode_provider_env

    env = {"AGENT_RUNTIME": "opencode", "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL": _ADDRESS}
    apply_opencode_provider_env(env, "opencode", _AGENT)
    assert "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL" not in env


@pytest.mark.parametrize("runtime", ["claude-code", "codex", "gemini-cli"])
def test_another_runtime_is_untouched(stored, runtime):
    from services.settings_service import apply_opencode_provider_env

    stored.set_agent_opencode_provider(_AGENT, _GOOD)
    env = {"AGENT_RUNTIME": runtime, "OPENCODE_PROVIDER_X_BASE_URL": "http://192.0.2.1/v1"}
    before = dict(env)
    apply_opencode_provider_env(env, runtime, _AGENT)
    assert env == before


def test_an_agent_on_a_managed_source_is_untouched(stored):
    from services import model_source_provider
    from services.settings_service import apply_opencode_provider_env

    stored.set_agent_opencode_provider(_AGENT, _GOOD)
    env = {"AGENT_RUNTIME": "opencode", model_source_provider.MARKER_ENV: "managed"}
    before = dict(env)
    apply_opencode_provider_env(env, "opencode", _AGENT)
    assert env == before
    labels = {"trinity.agent-name": _AGENT}
    from services.agent_service.helpers import check_opencode_provider_env_matches
    assert check_opencode_provider_env_matches(_container(env, labels)) is True


def test_a_cold_start_recreates_a_container_that_does_not_carry_the_setting(stored):
    from services.agent_service.helpers import check_opencode_provider_env_matches
    from services.settings_service import apply_opencode_provider_env

    labels = {"trinity.agent-name": _AGENT, "trinity.agent-runtime": "opencode"}
    base = {"AGENT_RUNTIME": "opencode"}
    assert check_opencode_provider_env_matches(_container(base, labels)) is True

    stored.set_agent_opencode_provider(_AGENT, _GOOD)
    assert check_opencode_provider_env_matches(_container(base, labels)) is False
    changed = {**base, "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL": "http://192.0.2.77/v1"}
    assert check_opencode_provider_env_matches(_container(changed, labels)) is False

    written = dict(base)
    apply_opencode_provider_env(written, "opencode", _AGENT)
    assert check_opencode_provider_env_matches(_container(written, labels)) is True

    stored.set_agent_opencode_provider(_AGENT, None)
    assert check_opencode_provider_env_matches(_container(written, labels)) is False
    planted = {**base, "OPENCODE_OLLAMA_BASE_URL": "http://192.0.2.51:11434"}
    assert check_opencode_provider_env_matches(_container(planted, labels)) is False


# ---------------------------------------------------------------------------
# 4. The fresh PostgreSQL build of the new column
# ---------------------------------------------------------------------------

def test_the_postgres_build_of_agent_ownership_drops_its_foreign_key():
    """`to_postgres_table_ddl` strips a table-level FOREIGN KEY only when its
    comma is followed by whitespace. A comment after the column above it
    (`col TEXT,  -- ...`) left `FOREIGN KEY (owner_id)` dangling, and every
    fresh PostgreSQL build failed with a syntax error."""
    from db.schema import TABLES, to_postgres_table_ddl

    ddl = to_postgres_table_ddl(TABLES["agent_ownership"])
    assert "opencode_provider TEXT" in ddl
    assert "FOREIGN KEY" not in ddl.upper()
    assert "REFERENCES" not in ddl.upper()
