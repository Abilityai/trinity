"""Who may put a new agent on the model source at create (ent#1597).

Drives the real ``crud.create_agent_internal`` up to the env build:

* F1 (ruled): an explicit ``model_source`` or ``model_tier`` on a create by any
  principal that is not a PERSON (an agent-scoped key, a loopback vouched for an
  agent, a system or ops key) is refused with a coded 403 before the provider is
  asked, so nothing is minted, staged or keyed. Ghost (ephemeral) creates
  included. ``require_person`` semantics: a session or the person's own user key.
* A person's create with the same fields reaches the provider unchanged.
* An agent's create with neither field still reaches the provider, so the
  instance default (the admin's standing choice) applies to it as to any
  other create.
* Item 5: between the mint and the env build, a raise in the token-coverage
  or run-limits code abandons a prepared source.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")
os.environ.setdefault("AGENT_AUTH_SECRET", "0" * 64)
os.environ.setdefault("SECRET_KEY", "x" * 32)
os.environ.setdefault("INTERNAL_API_SECRET", "y" * 32)
os.environ.setdefault("TRINITY_DB_PATH", str(Path(tempfile.gettempdir()) / "trinity-ent1597-acs.db"))
os.environ.setdefault("LOG_ARCHIVE_PATH", str(Path(tempfile.gettempdir()) / "trinity-ent1597-logs"))

import pytest

pytestmark = pytest.mark.unit

import services.agent_service.crud as _real_crud  # noqa: E402
import services.model_source_provider as msp  # noqa: E402
from fastapi import HTTPException  # noqa: E402

DEFAULT_LEVEL = "level-default"


@pytest.fixture(autouse=True)
def _pinned(monkeypatch):
    monkeypatch.setitem(sys.modules, "services.agent_service.crud", _real_crud)
    monkeypatch.setitem(sys.modules, "services.model_source_provider", msp)
    msp.clear_provider()
    yield
    msp.clear_provider()


class _Provider:
    """Mirrors the provider's create decision: a named source or level mints at
    that level, no field mints at the instance default."""

    def __init__(self):
        self.asked, self.mints, self.abandoned = [], [], []

    def agent_env(self, agent_name, runtime):
        return None

    def is_managed(self, agent_name):
        return False

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        return None

    def on_other_choice(self, agent_name):
        pass

    async def prepare_create(self, agent_name, runtime, request):
        self.asked.append(agent_name)
        level = (getattr(request, "model_tier", None) or "").strip() or DEFAULT_LEVEL
        self.mints.append((agent_name, level))
        return True

    def abandon_create(self, agent_name):
        self.abandoned.append(agent_name)


class _Stop(Exception):
    pass


def _wire(monkeypatch):
    mod = _real_crud
    seen = []

    async def _anoop(*a, **k):
        return None

    import services.template_source_policy as tsp
    monkeypatch.setattr(tsp, "enforce", _anoop)
    for name in ("_apply_ephemeral_pregates", "_check_name_availability", "clear_agent_breakers",
                 "_enforce_role_quota", "validate_base_image", "_check_custom_instructions",
                 "_check_runtime"):
        monkeypatch.setattr(mod, name, lambda *a, **k: None)
    monkeypatch.setattr(mod, "_guard_leftover_workspace_volume", _anoop)
    monkeypatch.setattr(mod, "_guard_leftover_side_volumes", _anoop)

    async def _tr(*a, **k):
        return SimpleNamespace(template_data={}, github_template_path=None, github_repo_for_agent=None,
                               github_pat_tier=None, github_pat_for_agent=None, declared_run_limits=None)

    monkeypatch.setattr(mod, "_resolve_template", _tr)
    monkeypatch.setattr(mod, "_stage_config_files",
                        lambda *a, **k: seen.append("staged") or (None, None, None, None))
    monkeypatch.setattr(mod, "_mint_agent_mcp_key",
                        lambda *a, **k: seen.append("mcp_key") or ("key", "http://mcp"))

    def _env(*a, **k):
        seen.append("env")
        raise _Stop()

    monkeypatch.setattr(mod, "_build_env_vars", _env)
    return mod, seen


def _agent_key():
    return SimpleNamespace(username="owner", id=1, role="admin", agent_name="parent",
                           mcp_scope="agent", vouched_source_agent=None)


def _vouched_loopback():
    return SimpleNamespace(username="owner", id=1, role="admin", agent_name=None,
                           mcp_scope="event_loopback", vouched_source_agent="parent")


def _person():
    return SimpleNamespace(username="owner", id=1, role="admin", agent_name=None,
                           mcp_scope=None, vouched_source_agent=None)


def _config(**fields):
    from models import AgentConfig

    return AgentConfig(name="scout", runtime="claude-code", **fields)


_EXPLICIT = [
    {"model_source": "managed"},
    {"model_tier": "level-top"},
    {"model_source": "managed", "model_tier": "level-top"},
    {"model_source": "managed", "ephemeral": {"max_executions": 1}},
]


@pytest.mark.parametrize("principal", [_agent_key, _vouched_loopback])
@pytest.mark.parametrize("fields", _EXPLICIT)
def test_an_agent_naming_the_source_or_level_is_refused_before_any_mint(monkeypatch, principal, fields):
    mod, seen = _wire(monkeypatch)
    provider = _Provider()
    msp.register_provider(provider)
    with pytest.raises(HTTPException) as e:
        asyncio.run(mod.create_agent_internal(_config(**fields), principal()))
    assert e.value.status_code == 403
    assert e.value.detail["code"] == "model_source_needs_a_person"
    assert "person" in e.value.detail["message"]
    assert provider.asked == [] and provider.mints == []
    assert seen == []


@pytest.mark.parametrize("fields", _EXPLICIT)
def test_a_person_naming_the_source_or_level_is_unchanged(monkeypatch, fields):
    mod, seen = _wire(monkeypatch)
    provider = _Provider()
    msp.register_provider(provider)
    with pytest.raises(_Stop):
        asyncio.run(mod.create_agent_internal(_config(**fields), _person()))
    assert provider.asked == ["scout"]
    assert seen == ["staged", "mcp_key", "env"]


@pytest.mark.parametrize("fields", [{}, {"ephemeral": {"max_executions": 1}}, {"model_source": "", "model_tier": " "}])
def test_the_instance_default_applies_to_an_agent_made_create(monkeypatch, fields):
    mod, seen = _wire(monkeypatch)
    provider = _Provider()
    msp.register_provider(provider)
    with pytest.raises(_Stop):
        asyncio.run(mod.create_agent_internal(_config(**fields), _agent_key()))
    assert provider.mints == [("scout", DEFAULT_LEVEL)]
    assert provider.asked == ["scout"]
    assert seen == ["staged", "mcp_key", "env"]


@pytest.mark.parametrize("fields,warmed", [({}, 1), ({"ephemeral": {"max_executions": 1}}, 0)])
def test_a_create_warms_the_derived_default_once_and_a_ghost_does_not(monkeypatch, fields, warmed):
    """trinity-enterprise#1350: the provider may have to fetch its answer."""
    mod, _seen = _wire(monkeypatch)
    calls = []

    async def _warm():
        calls.append(1)

    monkeypatch.setattr(mod.runtime_catalog, "warm_derived_default", _warm)
    with pytest.raises(_Stop):
        asyncio.run(mod.create_agent_internal(_config(**fields), _person()))
    assert len(calls) == warmed


def test_no_provider_an_agent_naming_the_source_is_still_refused(monkeypatch):
    """The rule is the caller's, not the provider's: refused with or without one."""
    mod, seen = _wire(monkeypatch)
    with pytest.raises(HTTPException) as e:
        asyncio.run(mod.create_agent_internal(_config(model_source="managed"), _agent_key()))
    assert e.value.detail["code"] == "model_source_needs_a_person"
    assert seen == []


# --- ruling: naming a field takes a PERSON (require_person semantics) ---------


def _system_key():
    return SimpleNamespace(username="owner", id=1, role="admin", agent_name=None,
                           mcp_scope="system", vouched_source_agent=None)


def _ops_key():
    return SimpleNamespace(username="owner", id=1, role="admin", agent_name=None,
                           mcp_scope="ops", vouched_source_agent=None)


def _user_key():
    return SimpleNamespace(username="owner", id=1, role="admin", agent_name=None,
                           mcp_scope="user", vouched_source_agent=None)


@pytest.mark.parametrize("principal", [_system_key, _ops_key])
@pytest.mark.parametrize("fields", _EXPLICIT)
def test_a_system_or_ops_key_naming_the_source_or_level_is_refused(monkeypatch, principal, fields):
    mod, seen = _wire(monkeypatch)
    provider = _Provider()
    msp.register_provider(provider)
    with pytest.raises(HTTPException) as e:
        asyncio.run(mod.create_agent_internal(_config(**fields), principal()))
    assert e.value.status_code == 403
    assert e.value.detail["code"] == "model_source_needs_a_person"
    assert provider.asked == [] and provider.mints == []
    assert seen == []


@pytest.mark.parametrize("principal", [_user_key, _person])
@pytest.mark.parametrize("fields", _EXPLICIT)
def test_a_persons_user_key_or_session_naming_the_source_is_allowed(monkeypatch, principal, fields):
    mod, seen = _wire(monkeypatch)
    provider = _Provider()
    msp.register_provider(provider)
    with pytest.raises(_Stop):
        asyncio.run(mod.create_agent_internal(_config(**fields), principal()))
    assert provider.asked == ["scout"]
    assert seen == ["staged", "mcp_key", "env"]


@pytest.mark.parametrize("principal", [_system_key, _ops_key])
def test_a_system_or_ops_create_naming_neither_field_gets_the_instance_default(monkeypatch, principal):
    mod, seen = _wire(monkeypatch)
    provider = _Provider()
    msp.register_provider(provider)
    with pytest.raises(_Stop):
        asyncio.run(mod.create_agent_internal(_config(), principal()))
    assert provider.mints == [("scout", DEFAULT_LEVEL)]
    assert seen == ["staged", "mcp_key", "env"]


# --- item 5: one abandon window from the mint to the env build ----------------


class _Boom(Exception):
    pass


def _wire_prepared(monkeypatch, *, repo=None):
    mod, seen = _wire(monkeypatch)
    if repo:
        async def _tr(*a, **k):
            return SimpleNamespace(template_data={}, github_template_path=None, github_repo_for_agent=repo,
                                   github_pat_tier="global", github_pat_for_agent="pat-placeholder",
                                   declared_run_limits=None)
        monkeypatch.setattr(mod, "_resolve_template", _tr)
    provider = _Provider()
    msp.register_provider(provider)
    return mod, seen, provider


def test_a_raise_in_the_token_coverage_abandons_the_prepared_source(monkeypatch):
    mod, seen, provider = _wire_prepared(monkeypatch, repo="example-org/example-repo")

    async def _coverage(*a, **k):
        raise _Boom()

    monkeypatch.setattr(mod.github_token_provider, "coverage", _coverage)
    with pytest.raises(_Boom):
        asyncio.run(mod.create_agent_internal(_config(model_source="managed"), _person()))
    assert seen == ["staged", "mcp_key"]
    assert provider.abandoned == ["scout"]


def test_a_raise_in_the_run_limits_code_abandons_the_prepared_source(monkeypatch):
    mod, seen, provider = _wire_prepared(monkeypatch)

    def _merge(*a, **k):
        raise _Boom()

    monkeypatch.setattr(mod.run_limits_policy, "merge_declared", _merge)
    with pytest.raises(_Boom):
        asyncio.run(mod.create_agent_internal(_config(model_source="managed"), _person()))
    assert seen == ["staged", "mcp_key"]
    assert provider.abandoned == ["scout"]


def test_an_env_build_failure_abandons_once(monkeypatch):
    mod, seen, provider = _wire_prepared(monkeypatch)
    with pytest.raises(_Stop):
        asyncio.run(mod.create_agent_internal(_config(model_source="managed"), _person()))
    assert provider.abandoned == ["scout"]


def test_nothing_prepared_nothing_abandoned(monkeypatch):
    mod, seen = _wire(monkeypatch)

    def _merge(*a, **k):
        raise _Boom()

    monkeypatch.setattr(mod.run_limits_policy, "merge_declared", _merge)
    with pytest.raises(_Boom):
        asyncio.run(mod.create_agent_internal(_config(), _person()))


def _vouched_without_loopback_flag():
    """The event-loopback JWT has ``mcp_scope`` None. ``is_event_loopback`` is the
    first layer; this principal has only the vouched source agent, so it reaches
    the second: the ``vouched_source_agent`` clause the gate shares with
    ``assert_person``."""
    return SimpleNamespace(username="owner", id=1, role="admin", agent_name=None,
                           mcp_scope=None, vouched_source_agent="parent")


@pytest.mark.parametrize("fields", _EXPLICIT)
def test_a_vouched_source_agent_alone_is_refused(monkeypatch, fields):
    mod, seen = _wire(monkeypatch)
    provider = _Provider()
    msp.register_provider(provider)
    with pytest.raises(HTTPException) as e:
        asyncio.run(mod.create_agent_internal(_config(**fields), _vouched_without_loopback_flag()))
    assert e.value.status_code == 403
    assert e.value.detail["code"] == "model_source_needs_a_person"
    assert provider.asked == [] and provider.mints == []
    assert seen == []
