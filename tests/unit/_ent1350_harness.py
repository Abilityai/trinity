"""Shared drivers for the trinity-enterprise#1350 seam tests (not collected).

Each driver runs the real production function: creation
(`crud._build_env_vars`), the config-drift recreate
(`lifecycle.recreate_container_with_updated_config`), the rebuild from nothing
(`lifecycle._apply_persisted_auth_env`) and the matcher
(`helpers.check_api_key_env_matches`).
"""
from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")
os.environ.setdefault("AGENT_AUTH_SECRET", "0" * 64)
os.environ.setdefault("SECRET_KEY", "x" * 32)
os.environ.setdefault("INTERNAL_API_SECRET", "y" * 32)
os.environ.setdefault("TRINITY_DB_PATH", str(Path(tempfile.gettempdir()) / "trinity-ent1350.db"))
os.environ.setdefault("LOG_ARCHIVE_PATH", str(Path(tempfile.gettempdir()) / "trinity-ent1350-logs"))

import services.agent_service as real_agent_service  # noqa: E402
import services.agent_service.crud as real_crud  # noqa: E402
import services.agent_service.helpers as real_helpers  # noqa: E402
import services.agent_service.lifecycle as real_lifecycle  # noqa: E402
import services.model_source_provider as msp  # noqa: E402
import services.runtime_catalog as real_catalog  # noqa: E402
import services.settings_service as real_settings  # noqa: E402

REAL_MODULES = {
    "services.agent_service": real_agent_service,
    "services.agent_service.crud": real_crud,
    "services.agent_service.helpers": real_helpers,
    "services.agent_service.lifecycle": real_lifecycle,
    "services.model_source_provider": msp,
    "services.runtime_catalog": real_catalog,
    "services.settings_service": real_settings,
}

PLATFORM_KEY = "platform-anthropic-placeholder"
SUB_TOKEN = "oauth-subscription-placeholder"
SOURCE_KEY = "source-key-placeholder"
OR_KEY = "instance-openrouter-placeholder"
OLLAMA = "http://ollama.example:11434"


class Provider:
    """A stand-in provider. ``managed`` agents are on the source; an OpenCode
    agent gets generic names, any other runtime is refused (as the private
    module does: OpenCode is the one runtime offered)."""

    def __init__(self, managed=("scout",), *, offered=("opencode",), wm=True, tier="level-b"):
        self.managed = set(managed)
        self.offered = set(offered)
        self.wm = wm
        self.tier = tier
        self.calls = []

    def agent_env(self, agent_name, runtime):
        self.calls.append(("agent_env", agent_name, runtime))
        if agent_name not in self.managed:
            return None
        if runtime not in self.offered:
            raise _Refusal(422, "runtime_not_supported", "Not for this runtime.")
        return {
            "TRINITY_MODEL_SOURCE_BASE_URL": "https://source.example/route",
            "TRINITY_MODEL_SOURCE_API_KEY": SOURCE_KEY,
            "TRINITY_MODEL_SOURCE_MODEL": self.tier,
            # Seam-owned names a provider must not be able to set:
            "OPENROUTER_API_KEY": "should-be-ignored",
            "ANTHROPIC_API_KEY": "should-be-ignored",
        }

    def is_managed(self, agent_name):
        self.calls.append(("is_managed", agent_name))
        return agent_name in self.managed

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        if agent_name not in self.managed:
            return None
        return self.tier

    def on_other_choice(self, agent_name):
        self.calls.append(("on_other_choice", agent_name))

    def would_manage(self, agent_name, runtime, request):
        self.calls.append(("would_manage", agent_name, runtime))
        return self.wm


class _Refusal(Exception):
    def __init__(self, status_code, code, message):
        self.status_code, self.code, self.message = status_code, code, message
        super().__init__(message)


def opencode_managed_env(tier="level-b") -> dict:
    return {
        "TRINITY_MODEL_SOURCE_BASE_URL": "https://source.example/route",
        "TRINITY_MODEL_SOURCE_API_KEY": SOURCE_KEY,
        "TRINITY_MODEL_SOURCE_MODEL": tier,
        "ANTHROPIC_API_KEY": "",
        "OPENROUTER_API_KEY": "",
        "TRINITY_MODEL_SOURCE": "managed",
        "TRINITY_MODEL_SOURCE_ENV": (
            "TRINITY_MODEL_SOURCE_API_KEY,TRINITY_MODEL_SOURCE_BASE_URL,TRINITY_MODEL_SOURCE_MODEL"),
    }


def fake_db(*, subscription=None, platform=True, guard=None):
    db = MagicMock()
    db.get_agent_subscription_id.return_value = subscription
    db.get_subscription_token.return_value = SUB_TOKEN if subscription else None
    db.get_use_platform_api_key.return_value = platform
    db.get_agent_github_pat.return_value = None
    db.get_git_config.return_value = None
    db.get_guardrails_config.return_value = guard
    db.get_resource_limits.return_value = None
    db.get_public_mount_path.return_value = "/home/developer/public"
    db.get_shared_folder_config.return_value = None
    db.get_file_sharing_enabled.return_value = False
    return db


def settings(monkeypatch, *, openrouter=OR_KEY, base_url=OLLAMA):
    s = real_settings.settings_service
    monkeypatch.setattr(s, "get_openrouter_api_key", lambda: openrouter)
    monkeypatch.setattr(s, "get_opencode_default_provider_base_url", lambda: base_url)


def rebuild_env(monkeypatch, agent, runtime, *, start=None, **db_kw) -> dict:
    mod = real_lifecycle
    monkeypatch.setattr(mod, "db", fake_db(**db_kw))
    monkeypatch.setattr(mod, "get_anthropic_api_key", lambda: PLATFORM_KEY)
    monkeypatch.setattr(mod, "_apply_git_env_from_db", lambda *a, **k: None)
    monkeypatch.setattr(mod, "derive_agent_token", lambda name: f"tok-{name}")
    monkeypatch.delenv("AGENT_TOOL_STALL_LIMIT_S", raising=False)
    monkeypatch.delenv("AGENT_IDLE_FINALIZE_S", raising=False)
    env = dict(start or {})
    mod._apply_persisted_auth_env(agent, env, runtime)
    return env


class Old:
    def __init__(self, env):
        self.status = "running"
        self.short_id = "cafe1234"
        self.attrs = {
            "Image": "sha256:old",
            "Config": {
                "Env": [f"{k}={v}" for k, v in env.items()],
                "Labels": {"trinity.ssh-port": "2222"},
                "Image": "trinity-agent-base:latest",
            },
            "Mounts": [],
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
        }


def recreate_env(monkeypatch, agent, old_env, **db_kw) -> dict:
    mod = real_lifecycle
    captured = {}

    async def _fake_provision(agent_name, **kwargs):
        captured.update(kwargs)
        return Old({})

    monkeypatch.setattr(mod, "_provision_folders_and_run_agent_container", _fake_provision)
    monkeypatch.setattr(mod, "container_stop", AsyncMock())
    monkeypatch.setattr(mod, "container_remove", AsyncMock())
    monkeypatch.setattr(mod, "validate_base_image", MagicMock())
    monkeypatch.setattr(mod, "image_get", AsyncMock(return_value=MagicMock(labels={})))
    monkeypatch.setattr(mod, "get_anthropic_api_key", lambda: PLATFORM_KEY)
    monkeypatch.setattr(mod, "get_agent_full_capabilities", lambda: False)
    monkeypatch.setattr(mod, "get_agent_default_resources", lambda: {"cpu": "2", "memory": "4g"})
    monkeypatch.setattr(mod, "derive_agent_token", lambda name: f"tok-{name}")
    monkeypatch.setattr(mod, "_apply_git_env_from_db", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_git_token_coverage", AsyncMock(return_value=False))
    monkeypatch.setattr(mod, "db", fake_db(**db_kw))
    monkeypatch.delenv("AGENT_TOOL_STALL_LIMIT_S", raising=False)
    monkeypatch.delenv("AGENT_IDLE_FINALIZE_S", raising=False)
    asyncio.run(mod.recreate_container_with_updated_config(agent, Old(old_env), "owner"))
    assert "env_vars" in captured, "the recreate never reached the provision tail"
    return captured["env_vars"]


def create_env(monkeypatch, agent, runtime, *, auto_sub=None) -> tuple:
    mod = real_crud
    monkeypatch.setattr(mod, "db", fake_db())
    monkeypatch.setattr(mod, "get_anthropic_api_key", lambda: PLATFORM_KEY)
    monkeypatch.setattr(mod, "_apply_gemini_and_otel_env", lambda c, e: None)
    monkeypatch.setattr(mod, "_apply_mcp_and_auth_env", lambda c, e, k, u: None)
    monkeypatch.setattr(mod, "_apply_github_env", lambda *a, **k: None)
    import services.subscription_service as subs
    sub = SimpleNamespace(id="sub-auto", name="auto") if auto_sub else None
    monkeypatch.setattr(subs, "select_subscription_for_new_agent", lambda: sub)
    mod.db.get_subscription_token.return_value = SUB_TOKEN if auto_sub else None
    for name in ("PULL_MODE_PILOT_AGENTS", "AGENT_TOOL_STALL_LIMIT_S", "AGENT_IDLE_FINALIZE_S",
                 "AGENT_TMP_SIZE"):
        monkeypatch.delenv(name, raising=False)
    config = SimpleNamespace(
        name=agent, runtime=runtime, runtime_model=None, template=None, run_limits=None,
    )
    tr = SimpleNamespace(github_repo_for_agent=None, github_pat_for_agent=None, fork_upstream_repo=None,
                         git_working_branch=None, git_token_broker=False)
    return mod._build_env_vars(config, None, "http://mcp", tr)


def container(env: dict, runtime="opencode"):
    env = dict(env, AGENT_RUNTIME=runtime)
    return SimpleNamespace(attrs={"Config": {"Env": [f"{k}={v}" for k, v in env.items()]}})


def matches(monkeypatch, env, runtime="opencode", **db_kw) -> bool:
    mod = real_helpers
    monkeypatch.setattr(mod, "db", fake_db(**db_kw))
    monkeypatch.setattr(mod, "get_anthropic_api_key", lambda: PLATFORM_KEY)
    return mod.check_api_key_env_matches(container(env, runtime), "scout")
