"""The create path decides the managed model source before it builds the
container env (trinity-enterprise#1597, E5; orchestrator addendum 08:55Z (a)).

Drives the real ``crud._create_env_with_model_source`` (the orchestrator's one
call before the env exists) and the real ``crud._rollback_failed_creation``:

* no provider (or a provider without the hook) — the env is exactly
  ``_build_env_vars``'s, nothing is prepared, nothing is abandoned (golden);
* a provider that prepares — it is asked before the env is built, so the first
  container starts on the source and no subscription is auto-assigned;
* a provider's named refusal — the create stops with its status and sentence
  before any env or container exists;
* a failure after preparing — the provider is told to abandon, from the env
  build and from the creation rollback.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")
os.environ.setdefault("AGENT_AUTH_SECRET", "0" * 64)
os.environ.setdefault("SECRET_KEY", "x" * 32)
os.environ.setdefault("INTERNAL_API_SECRET", "y" * 32)
os.environ.setdefault("TRINITY_DB_PATH", str(Path(tempfile.gettempdir()) / "trinity-ent1597.db"))
os.environ.setdefault("LOG_ARCHIVE_PATH", str(Path(tempfile.gettempdir()) / "trinity-ent1597-logs"))

import pytest

pytestmark = pytest.mark.unit

import services.agent_service.crud as _real_crud  # noqa: E402
import services.model_source_provider as msp  # noqa: E402
from fastapi import HTTPException  # noqa: E402

PLATFORM_KEY = "platform-key-placeholder"
SUB_TOKEN = "oauth-subscription-placeholder"
SOURCE_KEY = "source-key-placeholder"


@pytest.fixture(autouse=True)
def _pinned(monkeypatch):
    monkeypatch.setitem(sys.modules, "services.agent_service.crud", _real_crud)
    monkeypatch.setitem(sys.modules, "services.model_source_provider", msp)
    msp.clear_provider()
    yield
    msp.clear_provider()


class _Refusal(msp.ModelSourceCreateRefused):
    """A provider's named refusal: the provider raises the seam's class."""


class _Provider:
    def __init__(self, *, prepares=True, refuse=None, hook=True):
        self.managed = set()
        self.prepares, self.refuse = prepares, refuse
        self.calls, self.abandoned = [], []
        if not hook:
            self.prepare_create = None  # a provider from before the hook

    def agent_env(self, agent_name, runtime):
        return {"ANTHROPIC_AUTH_TOKEN": SOURCE_KEY} if agent_name in self.managed else None

    def is_managed(self, agent_name):
        return agent_name in self.managed

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        return None

    def on_other_choice(self, agent_name):
        pass

    async def prepare_create(self, agent_name, runtime, request):
        self.calls.append((agent_name, runtime, request))
        if self.refuse:
            raise self.refuse
        if self.prepares:
            self.managed.add(agent_name)
        return self.prepares

    def abandon_create(self, agent_name):
        self.abandoned.append(agent_name)
        self.managed.discard(agent_name)


def _wire(monkeypatch, *, auto_sub=True):
    mod = _real_crud
    db = MagicMock()
    db.get_subscription_token.return_value = SUB_TOKEN if auto_sub else None
    db.get_guardrails_config.return_value = None
    db.get_resource_limits.return_value = None
    db.get_shared_folder_config.return_value = None
    db.get_file_sharing_enabled.return_value = False
    monkeypatch.setattr(mod, "db", db)
    monkeypatch.setattr(mod, "get_anthropic_api_key", lambda: PLATFORM_KEY)
    monkeypatch.setattr(mod, "_apply_gemini_and_otel_env", lambda c, e: None)
    monkeypatch.setattr(mod, "_apply_mcp_and_auth_env", lambda c, e, k, u: None)
    monkeypatch.setattr(mod, "_apply_github_env", lambda *a, **k: None)
    import services.subscription_service as subs
    sub = SimpleNamespace(id="sub-auto", name="auto") if auto_sub else None
    monkeypatch.setattr(subs, "select_subscription_for_new_agent", lambda: sub)
    monkeypatch.delenv("PULL_MODE_PILOT_AGENTS", raising=False)
    return mod


def _config(name="scout", runtime="claude-code"):
    return SimpleNamespace(name=name, runtime=runtime, runtime_model=None, template=None, run_limits=None)


_TR = SimpleNamespace(github_repo_for_agent=None, github_pat_for_agent=None, fork_upstream_repo=None,
                      git_working_branch=None, git_token_broker=False)


def _create(mod, config):
    return asyncio.run(mod._create_env_with_model_source(config, None, "http://mcp", _TR))


# --- no provider: golden ------------------------------------------------------


@pytest.mark.parametrize("runtime", ["claude-code", "gemini-cli"])
def test_without_provider_the_create_env_is_todays(monkeypatch, runtime):
    mod = _wire(monkeypatch)
    expected = mod._build_env_vars(_config(runtime=runtime), None, "http://mcp", _TR)
    env, assigned, prepared = _create(mod, _config(runtime=runtime))
    assert (env, assigned) == expected
    assert prepared is False


def test_a_provider_without_the_hook_is_today(monkeypatch):
    mod = _wire(monkeypatch)
    msp.register_provider(_Provider(hook=False))
    env, assigned, prepared = _create(mod, _config())
    assert prepared is False
    assert assigned == "sub-auto"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SUB_TOKEN


# --- a provider that prepares --------------------------------------------------


def test_prepared_create_starts_on_the_source_without_auto_assign(monkeypatch):
    mod = _wire(monkeypatch)
    p = _Provider()
    msp.register_provider(p)
    config = _config()
    env, assigned, prepared = _create(mod, config)
    assert prepared is True
    assert p.calls == [("scout", "claude-code", config)]
    assert assigned is None
    assert env["ANTHROPIC_AUTH_TOKEN"] == SOURCE_KEY
    assert env[msp.MARKER_ENV] == msp.MARKER_VALUE
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env


@pytest.mark.parametrize("name,runtime", [("trinity-system", "claude-code")])
def test_non_claude_and_system_are_never_prepared(monkeypatch, name, runtime):
    mod = _wire(monkeypatch)
    p = _Provider()
    msp.register_provider(p)
    _env, _assigned, prepared = _create(mod, _config(name=name, runtime=runtime))
    assert prepared is False and p.calls == []


@pytest.mark.parametrize("runtime", ["gemini-cli", "codex", "opencode"])
def test_any_runtime_asks_the_provider_so_a_named_source_is_refused(monkeypatch, runtime):
    """The provider holds the runtime rule: a create naming the source on any
    runtime reaches it, and its named refusal stops the create."""
    mod = _wire(monkeypatch)
    built = []
    monkeypatch.setattr(mod, "_build_env_vars", lambda *a, **k: built.append(a))
    p = _Provider(refuse=_Refusal(422, "runtime_not_supported", "Not for this runtime."))
    msp.register_provider(p)
    with pytest.raises(HTTPException) as exc:
        _create(mod, _config(runtime=runtime))
    assert exc.value.status_code == 422
    assert exc.value.detail == {"code": "runtime_not_supported", "message": "Not for this runtime."}
    assert [c[1] for c in p.calls] == [runtime] and built == []


# OpenCode left this list in trinity-enterprise#1350: the seam carries it now.
@pytest.mark.parametrize("runtime", ["gemini-cli", "codex"])
def test_a_source_prepared_for_a_runtime_the_seam_cannot_start_fails_closed(monkeypatch, runtime):
    """No env is built here for a runtime other than Claude Code and OpenCode,
    so a provider that says yes for one is undone and the create stops."""
    mod = _wire(monkeypatch)
    p = _Provider()
    msp.register_provider(p)
    with pytest.raises(HTTPException) as exc:
        _create(mod, _config(name="scout", runtime=runtime))
    assert exc.value.status_code == 503
    assert p.abandoned == ["scout"] and p.managed == set()


def test_a_named_refusal_stops_the_create_before_the_env(monkeypatch):
    mod = _wire(monkeypatch)
    built = []
    monkeypatch.setattr(mod, "_build_env_vars", lambda *a, **k: built.append(a))
    msp.register_provider(_Provider(refuse=_Refusal(403, "no_allowance", "Your plan has no allowance.")))
    with pytest.raises(HTTPException) as exc:
        _create(mod, _config())
    assert exc.value.status_code == 403
    assert exc.value.detail == {"code": "no_allowance", "message": "Your plan has no allowance."}
    assert built == []


def test_an_unnamed_provider_failure_is_503_without_its_text(monkeypatch):
    mod = _wire(monkeypatch)
    msp.register_provider(_Provider(refuse=RuntimeError("leak " + SOURCE_KEY)))
    with pytest.raises(HTTPException) as exc:
        _create(mod, _config())
    assert exc.value.status_code == 503
    assert SOURCE_KEY not in str(exc.value.detail)


# --- a failure after preparing -------------------------------------------------


def test_env_build_failure_after_preparing_abandons(monkeypatch):
    mod = _wire(monkeypatch)
    p = _Provider()
    msp.register_provider(p)

    def boom(*a, **k):
        raise RuntimeError("env")

    monkeypatch.setattr(mod, "_build_env_vars", boom)
    with pytest.raises(RuntimeError):
        _create(mod, _config())
    assert p.abandoned == ["scout"]


@pytest.mark.parametrize("prepared,expected", [(True, ["scout"]), (False, [])])
def test_creation_rollback_abandons_only_a_prepared_source(monkeypatch, prepared, expected):
    mod = _wire(monkeypatch)
    p = _Provider()
    msp.register_provider(p)
    handles = mod._RollbackHandles(agent_name="scout", model_source_prepared=prepared)
    mod._rollback_failed_creation(handles)
    assert p.abandoned == expected


def test_abandon_never_raises(monkeypatch):
    p = _Provider()

    def boom(agent_name):
        raise RuntimeError("x " + SOURCE_KEY)

    p.abandon_create = boom
    msp.register_provider(p)
    msp.abandon_create("scout")  # logged, not raised
