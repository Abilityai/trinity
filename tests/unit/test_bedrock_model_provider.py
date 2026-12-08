"""Amazon Bedrock as the platform model provider for Claude Code agents.

The backend env (`TRINITY_MODEL_PROVIDER=bedrock` + `TRINITY_BEDROCK_*`) moves
every Claude Code agent onto Bedrock. Pinned here, through the real writers and
checks rather than their source text:

- the config: what parses, and every combination that cannot work refused with
  the env var it names (never a silent fall back to the API key);
- the one writer, `model_provider.apply_model_provider_env`, at each site that
  assembles a container env: creation (`crud._build_env_vars`), the drift
  recreate and the rebuild-from-nothing (`lifecycle`), with the API key and the
  subscription token removed, and a switch back to Anthropic leaving no Bedrock
  name behind;
- the drift check agrees with the writer, so a recreate converges in one pass;
- subscriptions are not auto-assigned or adopted while Bedrock serves the agents;
- auth mode reads "bedrock" on the per-agent status and the pressure batch;
- Gemini, Codex and OpenCode agents are untouched in every path;
- an agent's `.env` cannot set the Bedrock switch, the skip-auth flag or the
  Bedrock API key on a Claude agent (agent image + backend mirror);
- the create path refuses a broken config before any side effect.

Related flow: docs/memory/feature-flows/bedrock-model-provider.md
"""
from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")
os.environ.setdefault("AGENT_AUTH_SECRET", "0" * 64)
os.environ.setdefault("SECRET_KEY", "x" * 32)
os.environ.setdefault("INTERNAL_API_SECRET", "y" * 32)
os.environ.setdefault("TRINITY_DB_PATH", str(Path(tempfile.gettempdir()) / "trinity-bedrock.db"))
os.environ.setdefault("LOG_ARCHIVE_PATH", str(Path(tempfile.gettempdir()) / "trinity-bedrock-logs"))

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_EXECUTION_ENV = _REPO / "docker" / "base-image" / "agent_server" / "services" / "execution_env.py"

PLATFORM_KEY = "platform-key-placeholder"
OAUTH_TOKEN = "oauth-token-placeholder"
BEARER = "bedrock-api-key-placeholder"
GATEWAY = "https://bedrock-gateway.example.com"
AGENT = "bedrock-agent"

ALL_ENV = (
    "TRINITY_MODEL_PROVIDER", "TRINITY_BEDROCK_REGION", "TRINITY_BEDROCK_BASE_URL",
    "TRINITY_BEDROCK_SKIP_AUTH", "TRINITY_BEDROCK_BEARER_TOKEN",
)
BEDROCK_NAMES = (
    "CLAUDE_CODE_USE_BEDROCK", "AWS_REGION", "ANTHROPIC_BEDROCK_BASE_URL",
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "AWS_BEARER_TOKEN_BEDROCK",
)
GATEWAY_ENV = {
    "CLAUDE_CODE_USE_BEDROCK": "1",
    "AWS_REGION": "us-east-1",
    "ANTHROPIC_BEDROCK_BASE_URL": GATEWAY,
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
}


@pytest.fixture(autouse=True)
def _clean_provider_env(monkeypatch):
    for name in ALL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("PULL_MODE_PILOT_AGENTS", raising=False)


def _anthropic(monkeypatch):
    for name in ALL_ENV:
        monkeypatch.delenv(name, raising=False)


def _gateway(monkeypatch, region="us-east-1"):
    monkeypatch.setenv("TRINITY_MODEL_PROVIDER", "bedrock")
    monkeypatch.setenv("TRINITY_BEDROCK_REGION", region)
    monkeypatch.setenv("TRINITY_BEDROCK_BASE_URL", GATEWAY)
    monkeypatch.setenv("TRINITY_BEDROCK_SKIP_AUTH", "true")


def _bearer(monkeypatch):
    monkeypatch.setenv("TRINITY_MODEL_PROVIDER", "bedrock")
    monkeypatch.setenv("TRINITY_BEDROCK_REGION", "eu-west-1")
    monkeypatch.setenv("TRINITY_BEDROCK_BEARER_TOKEN", BEARER)


def _container(env: dict, labels: dict | None = None):
    return SimpleNamespace(
        status="running", id="c0ffee",
        attrs={"Config": {"Env": [f"{k}={v}" for k, v in env.items()], "Labels": dict(labels or {})},
               "HostConfig": {}},
    )


# ===========================================================================
# 1. The config
# ===========================================================================

class TestConfig:
    @pytest.mark.parametrize("value", [None, "", "anthropic", "  Anthropic "])
    def test_anthropic_is_the_default(self, monkeypatch, value):
        from services import model_provider as mp
        if value is not None:
            monkeypatch.setenv("TRINITY_MODEL_PROVIDER", value)
        # Bedrock settings alone switch nothing on.
        monkeypatch.setenv("TRINITY_BEDROCK_REGION", "us-east-1")
        assert mp.bedrock_config() is None
        assert mp.bedrock_enabled() is False
        assert mp.validate_model_provider_env() is None

    def test_gateway_mode_env(self, monkeypatch):
        from services import model_provider as mp
        _gateway(monkeypatch)
        assert mp.bedrock_config().container_env() == GATEWAY_ENV

    def test_bearer_mode_env(self, monkeypatch):
        from services import model_provider as mp
        _bearer(monkeypatch)
        assert mp.bedrock_config().container_env() == {
            "CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "eu-west-1",
            "AWS_BEARER_TOKEN_BEDROCK": BEARER,
        }

    def test_the_token_never_reaches_a_repr_or_the_boot_log(self, monkeypatch, caplog):
        from services import model_provider as mp
        _bearer(monkeypatch)
        cfg = mp.bedrock_config()
        assert BEARER not in repr(cfg)
        with caplog.at_level(logging.INFO, logger="services.model_provider"):
            description = mp.validate_model_provider_env()
        assert "eu-west-1" in description and "API key" in description
        assert BEARER not in description
        assert all(BEARER not in r.getMessage() for r in caplog.records)

    def test_no_gateway_and_no_token_warns_about_the_default_chain(self, monkeypatch, caplog):
        from services import model_provider as mp
        monkeypatch.setenv("TRINITY_MODEL_PROVIDER", "bedrock")
        monkeypatch.setenv("TRINITY_BEDROCK_REGION", "us-west-2")
        with caplog.at_level(logging.WARNING, logger="services.model_provider"):
            mp.validate_model_provider_env()
        assert any("default chain" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("env, named", [
        ({"TRINITY_MODEL_PROVIDER": "bedrock"}, "TRINITY_BEDROCK_REGION"),
        ({"TRINITY_MODEL_PROVIDER": "bedrock", "TRINITY_BEDROCK_REGION": "   "}, "TRINITY_BEDROCK_REGION"),
        ({"TRINITY_MODEL_PROVIDER": "bedrock", "TRINITY_BEDROCK_REGION": "US-EAST-1"}, "TRINITY_BEDROCK_REGION"),
        ({"TRINITY_MODEL_PROVIDER": "bedrock", "TRINITY_BEDROCK_REGION": "us-east-1/x"}, "TRINITY_BEDROCK_REGION"),
        ({"TRINITY_MODEL_PROVIDER": "vertex"}, "TRINITY_MODEL_PROVIDER"),
        ({"TRINITY_MODEL_PROVIDER": "bedrock", "TRINITY_BEDROCK_REGION": "us-east-1",
          "TRINITY_BEDROCK_SKIP_AUTH": "true"}, "TRINITY_BEDROCK_BASE_URL"),
        ({"TRINITY_MODEL_PROVIDER": "bedrock", "TRINITY_BEDROCK_REGION": "us-east-1",
          "TRINITY_BEDROCK_BASE_URL": GATEWAY, "TRINITY_BEDROCK_SKIP_AUTH": "true",
          "TRINITY_BEDROCK_BEARER_TOKEN": BEARER}, "TRINITY_BEDROCK_BEARER_TOKEN"),
        ({"TRINITY_MODEL_PROVIDER": "bedrock", "TRINITY_BEDROCK_REGION": "us-east-1",
          "TRINITY_BEDROCK_BASE_URL": "bedrock-gateway.example.com"}, "TRINITY_BEDROCK_BASE_URL"),
        ({"TRINITY_MODEL_PROVIDER": "bedrock", "TRINITY_BEDROCK_REGION": "us-east-1",
          "TRINITY_BEDROCK_BASE_URL": "ftp://gw.example.com"}, "TRINITY_BEDROCK_BASE_URL"),
        ({"TRINITY_MODEL_PROVIDER": "bedrock", "TRINITY_BEDROCK_REGION": "us-east-1",
          "TRINITY_BEDROCK_BASE_URL": GATEWAY, "TRINITY_BEDROCK_SKIP_AUTH": "sometimes"},
         "TRINITY_BEDROCK_SKIP_AUTH"),
    ])
    def test_a_config_that_cannot_work_is_refused_by_name(self, monkeypatch, env, named):
        from services import model_provider as mp
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        with pytest.raises(mp.ModelProviderConfigError, match=named):
            mp.bedrock_config()
        # The boot check is the same refusal, not a warning.
        with pytest.raises(mp.ModelProviderConfigError, match=named):
            mp.validate_model_provider_env()

    @pytest.mark.parametrize("region", ["us-east-1", "eu-central-2", "ap-southeast-4", "us-gov-west-1"])
    def test_real_region_shapes_parse(self, monkeypatch, region):
        from services import model_provider as mp
        monkeypatch.setenv("TRINITY_MODEL_PROVIDER", "bedrock")
        monkeypatch.setenv("TRINITY_BEDROCK_REGION", region)
        assert mp.bedrock_config().region == region

    def test_the_env_is_read_at_call_time(self, monkeypatch):
        """The AGENT_TOOL_STALL_LIMIT_S idiom: no caching, so a recreate after
        an env change sees the new value."""
        from services import model_provider as mp
        _gateway(monkeypatch, region="us-east-1")
        assert mp.bedrock_config().region == "us-east-1"
        monkeypatch.setenv("TRINITY_BEDROCK_REGION", "us-west-2")
        assert mp.bedrock_config().region == "us-west-2"


# ===========================================================================
# 2. The one writer
# ===========================================================================

class TestApplyModelProviderEnv:
    def test_bedrock_replaces_the_key_and_the_token(self, monkeypatch):
        from services.model_provider import apply_model_provider_env
        _gateway(monkeypatch)
        env = {"ANTHROPIC_API_KEY": PLATFORM_KEY, "CLAUDE_CODE_OAUTH_TOKEN": OAUTH_TOKEN, "OTHER": "x"}
        assert apply_model_provider_env(env, "claude-code") is True
        assert env == {**GATEWAY_ENV, "OTHER": "x"}

    @pytest.mark.parametrize("runtime", ["gemini-cli", "gemini", "codex", "opencode"])
    def test_non_claude_runtimes_are_untouched(self, monkeypatch, runtime):
        from services.model_provider import apply_model_provider_env
        _gateway(monkeypatch)
        env = {"ANTHROPIC_API_KEY": PLATFORM_KEY, "AWS_REGION": "ap-south-1", "GEMINI_API_KEY": "g"}
        before = dict(env)
        assert apply_model_provider_env(env, runtime) is False
        assert env == before

    def test_switching_back_to_anthropic_clears_every_owned_name(self, monkeypatch):
        from services.model_provider import apply_model_provider_env
        _anthropic(monkeypatch)
        env = {**GATEWAY_ENV, "AWS_BEARER_TOKEN_BEDROCK": BEARER, "OTHER": "x"}
        apply_model_provider_env(env, "claude-code")
        assert env == {"OTHER": "x"}

    def test_anthropic_mode_leaves_a_region_it_did_not_write(self, monkeypatch):
        from services.model_provider import apply_model_provider_env
        _anthropic(monkeypatch)
        env = {"AWS_REGION": "ap-south-1"}
        apply_model_provider_env(env, "claude-code")
        assert env == {"AWS_REGION": "ap-south-1"}

    def test_an_option_turned_off_is_removed_not_left_baked(self, monkeypatch):
        """Gateway first, then direct with a bearer token: the stale gateway
        names go."""
        from services.model_provider import apply_model_provider_env
        _gateway(monkeypatch)
        env: dict = {}
        apply_model_provider_env(env, "claude-code")
        monkeypatch.delenv("TRINITY_BEDROCK_BASE_URL")
        monkeypatch.delenv("TRINITY_BEDROCK_SKIP_AUTH")
        monkeypatch.setenv("TRINITY_BEDROCK_BEARER_TOKEN", BEARER)
        apply_model_provider_env(env, "claude-code")
        assert env == {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "us-east-1",
                       "AWS_BEARER_TOKEN_BEDROCK": BEARER}

    def test_two_passes_are_identical(self, monkeypatch):
        from services.model_provider import apply_model_provider_env
        _bearer(monkeypatch)
        env = {"ANTHROPIC_API_KEY": PLATFORM_KEY}
        apply_model_provider_env(env, None)  # unset runtime = claude-code
        first = dict(env)
        apply_model_provider_env(env, None)
        assert env == first

    def test_a_broken_config_raises_instead_of_writing(self, monkeypatch):
        from services.model_provider import ModelProviderConfigError, apply_model_provider_env
        monkeypatch.setenv("TRINITY_MODEL_PROVIDER", "bedrock")
        env = {"ANTHROPIC_API_KEY": PLATFORM_KEY}
        with pytest.raises(ModelProviderConfigError):
            apply_model_provider_env(env, "claude-code")
        assert env == {"ANTHROPIC_API_KEY": PLATFORM_KEY}


# ===========================================================================
# 3. Creation
# ===========================================================================

def _build_create_env(monkeypatch, runtime="claude-code"):
    """Drive the real `crud._build_env_vars` with the steps that need Docker,
    GitHub or MCP stubbed. Returns (env, auto_assigned_subscription_id, picker)."""
    from models import AgentConfig
    import services.agent_service.crud as crud
    import services.subscription_service as subs

    monkeypatch.setattr(crud, "get_anthropic_api_key", lambda: PLATFORM_KEY)
    monkeypatch.setattr(crud.db, "get_guardrails_config", lambda name: None)
    monkeypatch.setattr(crud.db, "get_subscription_token", lambda sid: OAUTH_TOKEN)
    picker = Mock(return_value=SimpleNamespace(id="sub-1", name="team-sub"))
    monkeypatch.setattr(subs, "select_subscription_for_new_agent", picker)
    for name in ("_apply_gemini_and_otel_env", "_apply_mcp_and_auth_env", "_apply_github_env"):
        monkeypatch.setattr(crud, name, lambda *a, **k: None)
    tr = SimpleNamespace(github_repo_for_agent=None, github_pat_for_agent=None,
                         fork_upstream_repo=None, git_working_branch=None, git_token_broker=None)
    env, sub_id = crud._build_env_vars(AgentConfig(name=AGENT, runtime=runtime), None, "", tr)
    return env, sub_id, picker


class TestCreate:
    def test_bedrock_create_env_and_no_subscription(self, monkeypatch):
        _gateway(monkeypatch)
        env, sub_id, picker = _build_create_env(monkeypatch)
        assert {k: env.get(k) for k in BEDROCK_NAMES} == {k: GATEWAY_ENV.get(k) for k in BEDROCK_NAMES}
        assert "ANTHROPIC_API_KEY" not in env and "CLAUDE_CODE_OAUTH_TOKEN" not in env
        assert sub_id is None
        picker.assert_not_called()

    def test_anthropic_create_is_unchanged(self, monkeypatch):
        """Contrast: without Bedrock the subscription is auto-assigned (#74)."""
        env, sub_id, picker = _build_create_env(monkeypatch)
        assert sub_id == "sub-1"
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == OAUTH_TOKEN
        assert not set(BEDROCK_NAMES) & set(env)

    @pytest.mark.parametrize("runtime", ["gemini-cli", "codex", "opencode"])
    def test_bedrock_create_leaves_non_claude_agents_alone(self, monkeypatch, runtime):
        _gateway(monkeypatch)
        env, sub_id, picker = _build_create_env(monkeypatch, runtime=runtime)
        assert not set(BEDROCK_NAMES) & set(env)
        assert env["ANTHROPIC_API_KEY"] == PLATFORM_KEY  # what _build_base_env always set
        assert sub_id is None
        picker.assert_not_called()

    def test_a_broken_config_refuses_the_create_before_side_effects(self, monkeypatch, tmp_path, caplog):
        import logging
        from fastapi import HTTPException
        from models import AgentConfig
        import services.agent_service.crud as crud

        monkeypatch.setattr(crud, "_STAGING_ROOT", str(tmp_path))
        monkeypatch.setenv("TRINITY_MODEL_PROVIDER", "bedrock")  # no region
        with caplog.at_level(logging.ERROR, logger=crud.logger.name), \
                pytest.raises(HTTPException) as exc:
            crud._stage_config_files(AgentConfig(name=AGENT), {}, None)
        assert exc.value.status_code == 503
        # #4284: fixed words + class name in the answer, the reason in the log.
        assert "ModelProviderConfigError" in exc.value.detail
        assert "TRINITY_BEDROCK_REGION" not in exc.value.detail
        assert "TRINITY_BEDROCK_REGION" in caplog.text

    def test_a_good_config_passes_the_create_gate(self, monkeypatch, tmp_path):
        from models import AgentConfig
        import services.agent_service.crud as crud

        monkeypatch.setattr(crud, "_STAGING_ROOT", str(tmp_path))
        _gateway(monkeypatch)
        crud._stage_config_files(AgentConfig(name=AGENT), {}, None)


# ===========================================================================
# 4. Recreate and rebuild-from-nothing
# ===========================================================================

def _stub_auth_db(monkeypatch, db, *, subscription_id="sub-1", use_platform_key=True):
    monkeypatch.setattr(db, "get_agent_subscription_id", lambda name: subscription_id)
    monkeypatch.setattr(db, "get_subscription_token", lambda sid: OAUTH_TOKEN)
    monkeypatch.setattr(db, "get_use_platform_api_key", lambda name: use_platform_key)


def _recreate(monkeypatch, old_env: dict, labels: dict | None = None, **db_kw) -> dict:
    """Drive the real `recreate_container_with_updated_config` (the #3106 /
    #3813 harness shape); return the env handed to the run tail."""
    from services.agent_service import lifecycle

    captured: dict = {}

    async def _fake_provision(name, **kw):
        captured.update(kw)
        return SimpleNamespace(name=f"agent-{name}")

    old = SimpleNamespace(
        attrs={
            "Config": {"Env": [f"{k}={v}" for k, v in old_env.items()],
                       "Image": "trinity-agent-base:latest",
                       "Labels": {"trinity.ssh-port": "2222", **(labels or {})}},
            "HostConfig": {"RestartPolicy": {}},
            "Mounts": [],
        },
        status="running",
    )
    monkeypatch.setattr(lifecycle, "_provision_folders_and_run_agent_container", _fake_provision)
    monkeypatch.setattr(lifecycle, "validate_base_image", lambda image: None)
    monkeypatch.setattr(lifecycle, "get_agent_full_capabilities", lambda: False)
    monkeypatch.setattr(lifecycle, "get_agent_default_resources", lambda: {"cpu": "2", "memory": "4g"})
    monkeypatch.setattr(lifecycle, "get_anthropic_api_key", lambda: PLATFORM_KEY)

    async def _noop(*a, **kw):
        return None
    monkeypatch.setattr(lifecycle, "container_stop", _noop)
    monkeypatch.setattr(lifecycle, "container_remove", _noop)

    async def _img(_i):
        return SimpleNamespace(labels={})
    monkeypatch.setattr(lifecycle, "image_get", _img)
    for name, val in (
        ("get_resource_limits", None), ("get_guardrails_config", None),
        ("get_agent_github_pat", None), ("get_git_config", None),
        ("get_public_mount_path", "/home/developer/public"),
    ):
        monkeypatch.setattr(lifecycle.db, name, (lambda v: (lambda *a, **k: v))(val))
    _stub_auth_db(monkeypatch, lifecycle.db, **db_kw)

    asyncio.run(lifecycle.recreate_container_with_updated_config(AGENT, old, "owner"))
    return captured["env_vars"]


def _persisted(monkeypatch, runtime: str, **db_kw) -> dict:
    from services.agent_service import lifecycle

    monkeypatch.setattr(lifecycle, "get_anthropic_api_key", lambda: PLATFORM_KEY)
    monkeypatch.setattr(lifecycle, "_apply_git_env_from_db", lambda *a, **k: None)
    monkeypatch.setattr(lifecycle.db, "get_guardrails_config", lambda name: None)
    _stub_auth_db(monkeypatch, lifecycle.db, **db_kw)
    env: dict = {}
    lifecycle._apply_persisted_auth_env(AGENT, env, runtime)
    return env


def _check(monkeypatch, env: dict, labels: dict | None = None, **db_kw) -> bool:
    from services.agent_service import helpers

    monkeypatch.setattr(helpers, "get_anthropic_api_key", lambda: PLATFORM_KEY)
    _stub_auth_db(monkeypatch, helpers.db, **db_kw)
    return helpers.check_api_key_env_matches(_container(env, labels), AGENT)


class TestRecreate:
    def test_a_subscription_agent_moves_onto_bedrock_and_converges(self, monkeypatch):
        _gateway(monkeypatch)
        env = _recreate(monkeypatch, {"AGENT_NAME": AGENT, "CLAUDE_CODE_OAUTH_TOKEN": OAUTH_TOKEN})
        assert {k: env.get(k) for k in BEDROCK_NAMES} == {k: GATEWAY_ENV.get(k) for k in BEDROCK_NAMES}
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env
        # The writer's output is what the checker wants: no recreate loop.
        assert _check(monkeypatch, env) is True

    def test_switching_back_restores_the_platform_key_and_converges(self, monkeypatch):
        _anthropic(monkeypatch)
        env = _recreate(monkeypatch, {"AGENT_NAME": AGENT, **GATEWAY_ENV}, subscription_id=None)
        assert not set(BEDROCK_NAMES) & set(env)
        assert env["ANTHROPIC_API_KEY"] == PLATFORM_KEY
        assert _check(monkeypatch, env, subscription_id=None) is True

    def test_a_codex_agent_is_untouched(self, monkeypatch):
        _gateway(monkeypatch)
        env = _recreate(monkeypatch, {"AGENT_NAME": AGENT, "AGENT_RUNTIME": "codex", "OPENAI_API_KEY": "o"},
                        labels={"trinity.agent-runtime": "codex"})
        assert not set(BEDROCK_NAMES) & set(env)
        assert env["OPENAI_API_KEY"] == "o"

    def test_a_broken_config_fails_the_recreate_loudly(self, monkeypatch):
        from services.model_provider import ModelProviderConfigError
        monkeypatch.setenv("TRINITY_MODEL_PROVIDER", "bedrock")
        with pytest.raises(ModelProviderConfigError):
            _recreate(monkeypatch, {"AGENT_NAME": AGENT})


class TestRebuildFromNothing:
    def test_bedrock_claude_agent(self, monkeypatch):
        _bearer(monkeypatch)
        env = _persisted(monkeypatch, "claude-code")
        assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
        assert env["AWS_BEARER_TOKEN_BEDROCK"] == BEARER
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env
        assert _check(monkeypatch, env) is True

    def test_anthropic_claude_agent_is_unchanged(self, monkeypatch):
        env = _persisted(monkeypatch, "claude-code")
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == OAUTH_TOKEN
        assert not set(BEDROCK_NAMES) & set(env)

    @pytest.mark.parametrize("runtime", ["gemini-cli", "codex"])
    def test_non_claude_agent_gets_no_bedrock(self, monkeypatch, runtime):
        _bearer(monkeypatch)
        env = _persisted(monkeypatch, runtime)
        assert not set(BEDROCK_NAMES) & set(env)


# ===========================================================================
# 5. The drift check
# ===========================================================================

class TestDrift:
    def test_current_bedrock_env_matches(self, monkeypatch):
        _gateway(monkeypatch)
        assert _check(monkeypatch, dict(GATEWAY_ENV)) is True

    @pytest.mark.parametrize("mutate", [
        lambda e: e.update(ANTHROPIC_API_KEY=PLATFORM_KEY),
        lambda e: e.update(CLAUDE_CODE_OAUTH_TOKEN=OAUTH_TOKEN),
        lambda e: e.update(AWS_REGION="us-west-2"),
        lambda e: e.pop("ANTHROPIC_BEDROCK_BASE_URL"),
        lambda e: e.pop("CLAUDE_CODE_SKIP_BEDROCK_AUTH"),
        lambda e: e.update(AWS_BEARER_TOKEN_BEDROCK=BEARER),
        lambda e: e.pop("CLAUDE_CODE_USE_BEDROCK"),
    ])
    def test_any_difference_from_the_writer_drifts(self, monkeypatch, mutate):
        _gateway(monkeypatch)
        env = dict(GATEWAY_ENV)
        mutate(env)
        assert _check(monkeypatch, env) is False

    def test_a_pre_bedrock_container_drifts_once_bedrock_is_on(self, monkeypatch):
        _gateway(monkeypatch)
        assert _check(monkeypatch, {"ANTHROPIC_API_KEY": PLATFORM_KEY}, subscription_id=None) is False

    def test_bedrock_names_left_after_switching_off_drift(self, monkeypatch):
        _anthropic(monkeypatch)
        env = {**GATEWAY_ENV, "ANTHROPIC_API_KEY": PLATFORM_KEY}
        assert _check(monkeypatch, env, subscription_id=None) is False

    def test_a_non_claude_container_keeps_the_existing_rules(self, monkeypatch):
        """Bedrock on, a Codex container with the platform key as SUB-002
        expects it: no drift (and no Bedrock names wanted)."""
        _gateway(monkeypatch)
        env = {"AGENT_RUNTIME": "codex", "ANTHROPIC_API_KEY": PLATFORM_KEY}
        assert _check(monkeypatch, env, {"trinity.agent-runtime": "codex"}, subscription_id=None) is True


# ===========================================================================
# 6. Subscriptions and auth mode
# ===========================================================================

class TestSubscriptionsStandAside:
    def test_no_agent_is_credentialless_under_bedrock(self, monkeypatch):
        import services.subscription_service as subs
        monkeypatch.setattr(subs, "instance_has_api_key", lambda: False)
        monkeypatch.setattr(subs.db, "get_agent_subscription_map", lambda *a: {
            AGENT: {"subscription_id": None, "use_platform_api_key": True}})
        assert subs.credentialless_agent_names() == [AGENT]  # contrast
        _gateway(monkeypatch)
        assert subs.credentialless_agent_names() == []

    def test_no_next_step_sentence_under_bedrock(self, monkeypatch):
        import services.subscription_service as subs
        _gateway(monkeypatch)
        monkeypatch.setattr(subs.db, "get_agent_subscription_id",
                            Mock(side_effect=AssertionError("not consulted under Bedrock")))
        assert subs.no_credential_next_step(AGENT) is None

    def test_first_credential_connects_nobody_under_bedrock(self, monkeypatch):
        import database
        import services.subscription_service as subs
        _gateway(monkeypatch)
        monkeypatch.setattr(database.db, "list_agents_awaiting_first_credential",
                            Mock(side_effect=AssertionError("not consulted under Bedrock")))
        assert subs.connect_agents_to_first_credential("sub-1") == 0

    def test_claude_auth_counts_as_configured_under_bedrock(self, monkeypatch):
        import database
        import services.settings_service as ss
        import services.subscription_service as subs
        monkeypatch.setattr(ss, "get_anthropic_api_key", lambda: "")
        monkeypatch.setattr(database.db, "has_any_subscription", lambda: False)
        assert subs.is_claude_auth_configured() is False  # contrast
        _gateway(monkeypatch)
        assert subs.is_claude_auth_configured() is True


class TestAuthMode:
    def test_derive_auth_mode_puts_bedrock_first(self):
        from services.subscription_service import derive_auth_mode
        assert derive_auth_mode(True, True, bedrock=True) == "bedrock"
        assert derive_auth_mode(True, True) == "subscription"
        assert derive_auth_mode(False, True) == "api_key"
        assert derive_auth_mode(False, False) == "not_configured"

    def _status(self, monkeypatch, runtime):
        import services.docker_service as ds
        import services.subscription_service as subs
        monkeypatch.setattr(subs.db, "get_agent_subscription",
                            lambda name: SimpleNamespace(id="sub-1", name="team-sub"))
        monkeypatch.setattr(subs.db, "get_use_platform_api_key", lambda name: True)
        lookup = Mock(return_value=runtime)
        monkeypatch.setattr(ds, "get_agent_runtime", lookup)
        return asyncio.run(subs.get_agent_auth_mode(AGENT)), lookup

    def test_a_claude_agent_reports_bedrock(self, monkeypatch):
        _gateway(monkeypatch)
        status, _ = self._status(monkeypatch, "claude-code")
        assert status.auth_mode == "bedrock"
        assert status.subscription_name is None and status.subscription_id is None

    def test_a_codex_agent_keeps_its_mode(self, monkeypatch):
        _gateway(monkeypatch)
        status, _ = self._status(monkeypatch, "codex")
        assert status.auth_mode == "subscription"

    def test_anthropic_mode_never_asks_docker(self, monkeypatch):
        status, lookup = self._status(monkeypatch, "claude-code")
        assert status.auth_mode == "subscription"
        lookup.assert_not_called()

    def test_the_pressure_batch_reports_bedrock(self, monkeypatch):
        import routers.agents as agents_router
        import services.agent_service.helpers as helpers
        import services.docker_service as ds
        import services.subscription_headroom_service as shs

        _gateway(monkeypatch)
        monkeypatch.setattr(helpers, "visible_agent_names", lambda user: None)
        monkeypatch.setattr(agents_router.db, "get_agent_subscription_map", lambda names=None: {
            "claude-one": {"subscription_id": "sub-1", "subscription_name": "team-sub",
                           "use_platform_api_key": True},
            "codex-one": {"subscription_id": None, "subscription_name": None,
                          "use_platform_api_key": True},
        })

        async def _states(ids):
            return {}
        monkeypatch.setattr(shs, "pressure_states", _states)
        monkeypatch.setattr(ds, "agent_container_runtimes",
                            lambda: {"claude-one": "claude-code", "codex-one": "codex"})

        resp = asyncio.run(agents_router.get_subscription_pressure(current_user=SimpleNamespace()))
        rows = {r.agent_name: r for r in resp.agents}
        assert rows["claude-one"].auth_mode == "bedrock"
        assert rows["claude-one"].subscription_name is None
        assert rows["codex-one"].auth_mode == "api_key"


# ===========================================================================
# 7. The agent's .env cannot set the Bedrock names on Claude
# ===========================================================================

def _execution_env(monkeypatch, baseline: dict):
    for key in (*BEDROCK_NAMES, "AGENT_RUNTIME"):
        monkeypatch.delenv(key, raising=False)
    spec = importlib.util.spec_from_file_location("_execution_env_bedrock", _EXECUTION_ENV)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.INITIAL_ENV = dict(baseline)
    return mod


AGENT_SIDE_PROTECTED = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "AWS_BEARER_TOKEN_BEDROCK")


class TestAgentEnvCannotRepointBedrock:
    def test_the_container_values_win_over_env(self, monkeypatch, tmp_path):
        baseline = {"AGENT_RUNTIME": "claude-code", "CLAUDE_CODE_USE_BEDROCK": "1",
                    "AWS_BEARER_TOKEN_BEDROCK": BEARER, "AWS_REGION": "eu-west-1"}
        mod = _execution_env(monkeypatch, baseline)
        env_file = tmp_path / ".env"
        env_file.write_text("CLAUDE_CODE_USE_BEDROCK=0\nCLAUDE_CODE_SKIP_BEDROCK_AUTH=1\n"
                            "AWS_BEARER_TOKEN_BEDROCK=someone-elses\nCANARY=kept\n")
        env = mod.build_execution_env(env_file=env_file)
        assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
        assert env["AWS_BEARER_TOKEN_BEDROCK"] == BEARER
        assert "CLAUDE_CODE_SKIP_BEDROCK_AUTH" not in env
        assert env["CANARY"] == "kept"
        assert set(mod.refused_env_names(env_file)) == set(AGENT_SIDE_PROTECTED)

    def test_a_claude_agents_env_may_still_set_its_own_region(self, monkeypatch, tmp_path):
        """AWS_REGION is read by the agent's own AWS tools too, so it is not
        protected; the trade-off is documented in the operator guide."""
        mod = _execution_env(monkeypatch, {"AGENT_RUNTIME": "claude-code", "AWS_REGION": "eu-west-1"})
        env_file = tmp_path / ".env"
        env_file.write_text("AWS_REGION=ap-south-1\n")
        assert mod.build_execution_env(env_file=env_file)["AWS_REGION"] == "ap-south-1"

    @pytest.mark.parametrize("runtime", ["gemini", "codex", "opencode"])
    def test_other_runtimes_may_set_them(self, monkeypatch, tmp_path, runtime):
        mod = _execution_env(monkeypatch, {"AGENT_RUNTIME": runtime})
        env_file = tmp_path / ".env"
        env_file.write_text("".join(f"{n}=v\n" for n in AGENT_SIDE_PROTECTED))
        env = mod.build_execution_env(env_file=env_file)
        assert {n: env.get(n) for n in AGENT_SIDE_PROTECTED} == {n: "v" for n in AGENT_SIDE_PROTECTED}

    def test_a_credential_ask_cannot_name_them(self):
        from services import credential_ask_policy as policy
        for name in AGENT_SIDE_PROTECTED:
            assert policy.credential_name_problem(name) == "reserved", name


# ===========================================================================
# 8. The agent's own failure message
# ===========================================================================

def test_a_bedrock_agent_is_not_told_it_has_no_authentication(monkeypatch):
    from agent_server.services import error_classifier

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
    assert "No authentication configured" in error_classifier._diagnose_exit_failure(1)  # contrast
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    assert "No authentication configured" not in error_classifier._diagnose_exit_failure(1)
