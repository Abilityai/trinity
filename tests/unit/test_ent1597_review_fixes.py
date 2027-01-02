"""The review's fixes on the public side of the managed model source seam
(trinity-enterprise#1597, rulings 2026-12-17 11:25Z).

3 · the provider is asked before anything is minted or staged: a refused create
leaves no MCP key, file or row.
4 · a start refused by the source answers 409 with the provider's code and
sentence, never a 500.
5 · a held key row decides every turn: blank model, stored pin, the stored
default and a non-Claude runtime all ask the provider, and its refusal is
never swallowed.
6 · automatic credential assignment never moves a managed agent.
8 · only ``use_platform_api_key: true`` is another way to pay.

Each also shows that an agent with no key row, and an install with no
provider, behave as before.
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
os.environ.setdefault("TRINITY_DB_PATH", str(Path(tempfile.gettempdir()) / "trinity-ent1597-rf.db"))
os.environ.setdefault("LOG_ARCHIVE_PATH", str(Path(tempfile.gettempdir()) / "trinity-ent1597-logs"))

import pytest

pytestmark = pytest.mark.unit

import services.agent_service.crud as _real_crud  # noqa: E402
import services.model_source_provider as msp  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from services.model_catalog import InvalidModelError  # noqa: E402

SENTENCE = "This agent's plan does not cover it."


@pytest.fixture(autouse=True)
def _pinned(monkeypatch):
    monkeypatch.setitem(sys.modules, "services.agent_service.crud", _real_crud)
    monkeypatch.setitem(sys.modules, "services.model_source_provider", msp)
    msp.clear_provider()
    yield
    msp.clear_provider()


class _Refusal(Exception):
    def __init__(self, status_code, code, message):
        self.status_code, self.code, self.message = status_code, code, message
        super().__init__(message)


class _CreateRefusal(msp.ModelSourceCreateRefused):
    """A create refusal as the real provider raises it: a subclass of the
    seam's class (the enterprise ``AgentModelsRefusal`` is one), passed on as
    raised. The seam no longer rebuilds a refusal from an exception's shape."""


class _Provider:
    """A provider holding rows for ``managed``; ``refuse`` makes every turn and
    env read refuse; ``fail`` makes them raise an unnamed error."""

    def __init__(self, managed=(), refuse=False, fail=False, refuse_create=None):
        self.managed, self.refuse, self.fail = set(managed), refuse, fail
        self.refuse_create = refuse_create
        self.asked, self.left = [], []

    def agent_env(self, agent_name, runtime):
        if agent_name not in self.managed:
            return None
        if self.refuse:
            raise _Refusal(403, "made_up_refusal", SENTENCE)
        return {"SOURCE": "x"}

    def is_managed(self, agent_name):
        return agent_name in self.managed

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        self.asked.append((requested, stored))
        if agent_name not in self.managed:
            return None
        if self.fail:
            raise RuntimeError("unnamed")
        if self.refuse:
            raise InvalidModelError(SENTENCE)
        return "level-own"

    def on_other_choice(self, agent_name):
        self.left.append(agent_name)

    async def prepare_create(self, agent_name, runtime, request):
        if self.refuse_create:
            raise self.refuse_create
        return False


# --- 5: every turn of a held row asks the provider ------------------------------


@pytest.mark.parametrize("runtime", ["claude-code", "gemini-cli"])
def test_a_blank_interactive_model_asks_the_provider(runtime):
    p = _Provider(managed={"a1"})
    msp.register_provider(p)
    assert msp.validate_dispatch("a1", "", runtime) == "level-own"
    assert p.asked == [(None, False)]


@pytest.mark.parametrize("kind", ["blank", "pin", "default", "non-claude"])
def test_a_refusal_is_never_swallowed(kind):
    msp.register_provider(_Provider(managed={"a1"}, refuse=True))
    with pytest.raises(InvalidModelError, match="plan does not cover"):
        if kind == "blank":
            msp.validate_dispatch("a1", None, "claude-code")
        elif kind == "pin":
            msp.stored_pin_model("a1", "claude-code", "some-model")
        elif kind == "default":
            msp.managed_default_model("a1", "claude-code", None)
        else:
            msp.validate_dispatch("a1", "x", "codex")


def test_a_blank_stored_pin_asks_the_provider():
    p = _Provider(managed={"a1"})
    msp.register_provider(p)
    assert msp.stored_pin_model("a1", "claude-code", None) == "level-own"


def test_a_provider_failure_on_a_held_row_refuses_rather_than_passes():
    msp.register_provider(_Provider(managed={"a1"}, fail=True))
    for call in (lambda: msp.validate_dispatch("a1", "m", "claude-code"),
                 lambda: msp.stored_pin_model("a1", "claude-code", "m"),
                 lambda: msp.managed_default_model("a1", "claude-code", "m")):
        with pytest.raises(InvalidModelError):
            call()


def test_a_non_claude_runtime_with_a_row_is_managed_and_refused_at_start():
    msp.register_provider(_Provider(managed={"a1"}, refuse=True))
    assert msp.is_managed("a1", "gemini-cli") is True
    with pytest.raises(msp.ModelSourceUnavailable) as e:
        msp.agent_env("a1", "gemini-cli")
    assert e.value.code == "made_up_refusal" and str(e.value) == SENTENCE


@pytest.mark.parametrize("provider", [None, "no-row"])
@pytest.mark.parametrize("runtime", ["claude-code", "gemini-cli"])
def test_no_row_or_no_provider_is_unchanged(provider, runtime):
    from services.model_catalog import validate_dispatch_model

    if provider:
        msp.register_provider(_Provider())
    assert msp.is_managed("a1", runtime) is False
    assert msp.agent_env("a1", runtime) is None
    assert msp.stored_pin_model("a1", runtime, None) is None
    assert msp.stored_pin_model("a1", runtime, "pinned") == "pinned"
    assert msp.managed_default_model("a1", runtime, "x") is None
    assert msp.validate_dispatch("a1", "", runtime) == validate_dispatch_model("", runtime=runtime)


# --- 4: a refused start is 409 with the provider's code and sentence ---------------


def _start(monkeypatch, exc):
    import routers.agents as ra

    async def _boom(*a, **k):
        raise exc

    monkeypatch.setattr(ra, "start_agent_internal", _boom)
    monkeypatch.setattr(ra, "enforce_agent_spawn_scope", lambda *a, **k: None)
    fn = getattr(ra.start_agent_endpoint, "__wrapped__", ra.start_agent_endpoint)
    return asyncio.run(fn(agent_name="a1", request=MagicMock(),
                          current_user=SimpleNamespace(mcp_scope=None, username="u")))


def test_a_start_refused_by_the_source_is_409_with_code_and_sentence(monkeypatch):
    with pytest.raises(HTTPException) as e:
        _start(monkeypatch, msp.ModelSourceUnavailable(SENTENCE, code="made_up_refusal"))
    assert e.value.status_code == 409
    assert e.value.detail == {"code": "made_up_refusal", "message": SENTENCE}


def test_any_other_start_failure_is_still_500(monkeypatch):
    with pytest.raises(HTTPException) as e:
        _start(monkeypatch, RuntimeError("boom"))
    assert e.value.status_code == 500


# --- 3: the provider is asked before anything is minted or staged -----------------


def _wire_create(monkeypatch):
    mod = _real_crud
    seen = []

    async def _anoop(*a, **k):
        return None

    import services.template_source_policy as tsp
    monkeypatch.setattr(tsp, "enforce", _anoop)
    monkeypatch.setattr(mod, "_apply_ephemeral_pregates", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_check_name_availability", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_guard_leftover_workspace_volume", _anoop)
    monkeypatch.setattr(mod, "_guard_leftover_side_volumes", _anoop)
    monkeypatch.setattr(mod, "clear_agent_breakers", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_enforce_role_quota", lambda *a, **k: None)
    monkeypatch.setattr(mod, "validate_base_image", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_check_custom_instructions", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_check_runtime", lambda *a, **k: None)

    async def _tr(*a, **k):
        return SimpleNamespace(template_data={}, github_template_path=None, github_repo_for_agent=None,
                               github_pat_tier=None, github_pat_for_agent=None, declared_run_limits=None,
                               git_instance_id=None, copy_snapshot=None)

    monkeypatch.setattr(mod, "_resolve_template", _tr)

    def _stage(*a, **k):
        seen.append("staged")
        return (None, None, None, None)

    def _mint(*a, **k):
        seen.append("mcp_key")
        return ("key", "http://mcp")

    monkeypatch.setattr(mod, "_stage_config_files", _stage)
    monkeypatch.setattr(mod, "_mint_agent_mcp_key", _mint)
    return mod, seen


def _person():
    """A signed-in session (``mcp_scope`` None): the create names the source, and
    since 522712e7a only a person may (a principal with no ``mcp_scope`` fails
    closed and is refused 403 before the provider is asked)."""
    return SimpleNamespace(username="u", id=1, role="admin", mcp_scope=None,
                           agent_name=None, vouched_source_agent=None)


def _config():
    from models import AgentConfig

    return AgentConfig(name="scout", runtime="gemini-cli", model_source="managed")


def test_a_refused_create_mints_and_stages_nothing(monkeypatch):
    mod, seen = _wire_create(monkeypatch)
    msp.register_provider(_Provider(refuse_create=_CreateRefusal(422, "made_up_refusal", SENTENCE)))
    with pytest.raises(HTTPException) as e:
        asyncio.run(mod.create_agent_internal(_config(), _person()))
    assert e.value.status_code == 422 and e.value.detail["code"] == "made_up_refusal"
    assert e.value.detail["message"] == SENTENCE
    assert seen == []


def test_a_create_failure_of_another_class_is_unavailable_and_stages_nothing(monkeypatch):
    """An exception merely shaped like a refusal (status_code/code/message, not
    the seam's class) is an unnamed failure: 503, its text never shown, and the
    create still mints and stages nothing."""
    mod, seen = _wire_create(monkeypatch)
    msp.register_provider(_Provider(refuse_create=_Refusal(422, "made_up_refusal", SENTENCE)))
    with pytest.raises(HTTPException) as e:
        asyncio.run(mod.create_agent_internal(_config(), _person()))
    assert e.value.status_code == 503 and e.value.detail["code"] == "model_source_unavailable"
    assert SENTENCE not in str(e.value.detail)
    assert seen == []


@pytest.mark.parametrize("provider", [None, "no-row"])
def test_without_a_refusal_staging_and_the_key_come_as_before(monkeypatch, provider):
    mod, seen = _wire_create(monkeypatch)
    if provider:
        msp.register_provider(_Provider())

    class _Stop(Exception):
        pass

    def _env(*a, **k):
        raise _Stop()

    monkeypatch.setattr(mod, "_build_env_vars", _env)
    with pytest.raises(_Stop):
        asyncio.run(mod.create_agent_internal(_config(), _person()))
    assert seen == ["staged", "mcp_key"]


# --- 6: automatic assignment never moves a managed agent ---------------------------


def test_first_credential_connect_skips_a_managed_agent(monkeypatch):
    import database
    import services.docker_service as ds
    import services.subscription_service as subs

    db = MagicMock()
    db.list_agents_awaiting_first_credential.return_value = ["a1", "b1"]
    monkeypatch.setattr(database, "db", db)
    monkeypatch.setattr(ds, "agent_container_runtimes", lambda: {})
    monkeypatch.setattr(ds, "agent_container_states", lambda: {})
    msp.register_provider(_Provider(managed={"a1"}))
    subs.connect_agents_to_first_credential("sub-1")
    assert [c.args for c in db.assign_subscription_to_agent.call_args_list] == [("b1", "sub-1")]


def test_adoption_skips_a_managed_agent(monkeypatch):
    import services.subscription_service as subs

    db = MagicMock()
    db.get_agent_subscription_id.return_value = None
    monkeypatch.setattr(subs, "db", db)
    msp.register_provider(_Provider(managed={"a1"}))
    status, _ = subs._decide_and_assign("a1", SimpleNamespace(id="sub-1"))
    assert status == "managed"
    db.assign_subscription_to_agent.assert_not_called()
    msp.clear_provider()
    assert subs._decide_and_assign("a1", SimpleNamespace(id="sub-1"))[0] == "assigned"


# --- 8: only `use_platform_api_key: true` is another way to pay ---------------------


@pytest.mark.parametrize("value,left", [(True, ["a1"]), (False, [])])
def test_only_turning_the_platform_key_on_leaves_the_source(monkeypatch, value, left):
    import services.agent_service.api_key as ak

    monkeypatch.setattr(ak, "db", MagicMock())
    monkeypatch.setattr(ak, "agent_may_reach", lambda *a, **k: True)
    monkeypatch.setattr(ak, "get_agent_container", lambda a: object())
    p = _Provider(managed={"a1"})
    msp.register_provider(p)
    asyncio.run(ak.update_agent_api_key_setting_logic(
        "a1", {"use_platform_api_key": value}, SimpleNamespace(username="u"), MagicMock()))
    assert p.left == left


# --- the Docker-unavailable answer abandons a prepared source ---------------------


def test_docker_unavailable_abandons_a_prepared_source_once(monkeypatch):
    """The env build succeeds on a prepared source, then Docker is not there: the
    create answers 503 and the provider is told to abandon, exactly once."""
    mod, seen = _wire_create(monkeypatch)

    class _Preparing(_Provider):
        def __init__(self):
            super().__init__()
            self.abandoned = []

        async def prepare_create(self, agent_name, runtime, request):
            return True

        def abandon_create(self, agent_name):
            self.abandoned.append(agent_name)

    p = _Preparing()
    msp.register_provider(p)
    monkeypatch.setattr(mod, "_build_env_vars", lambda *a, **k: ({}, None))
    monkeypatch.setattr(mod, "_reserve_ephemeral_slot", lambda *a, **k: (False, None))
    monkeypatch.setattr(mod.docker_service, "get_docker_client", lambda: None)
    from models import AgentConfig

    config = AgentConfig(name="scout", runtime="claude-code", model_source="managed")
    with pytest.raises(HTTPException) as e:
        asyncio.run(mod.create_agent_internal(config, _person()))
    assert e.value.status_code == 503 and "Docker not available" in e.value.detail
    assert seen == ["staged", "mcp_key"]
    assert p.abandoned == ["scout"]
