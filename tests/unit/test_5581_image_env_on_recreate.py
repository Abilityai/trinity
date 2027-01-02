"""#5581: a recreated agent's image facts are the new image's, not the first one's.

``recreate_container_with_updated_config`` seeds the new environment from the old
container's ``Config.Env``, which also holds what the image set for itself. Docker
lets a passed variable win over the image's, so ``TRINITY_BASE_VERSION`` named the
agent's first image for ever.

Only the Docker daemon is replaced here. The stand-in merges the environment as
Docker does: the image's variables, then the caller's over them.
"""
from __future__ import annotations

import asyncio
import os
import re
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
os.environ.setdefault("TRINITY_DB_PATH", str(Path(tempfile.gettempdir()) / "trinity-5581.db"))
os.environ.setdefault("LOG_ARCHIVE_PATH", str(Path(tempfile.gettempdir()) / "trinity-5581-logs"))

import docker
import pytest

pytestmark = pytest.mark.unit

_DOCKERFILE = Path(__file__).resolve().parents[2] / "docker" / "base-image" / "Dockerfile"
TAG = "trinity-agent-base:latest"
AGENT = "scout"

# Values no Dockerfile or VERSION file carries.
OLD_FACTS = {"TRINITY_BASE_VERSION": "0.3.1", "PYTHON_VERSION": "3.9.1",
             "PYTHON_SHA256": "old-sha", "GPG_KEY": "old-key"}
NEW_FACTS = {"TRINITY_BASE_VERSION": "0.4.7", "PYTHON_VERSION": "3.9.2",
             "PYTHON_SHA256": "new-sha", "GPG_KEY": "new-key"}
DEFAULTS = {"TZ": "Etc/UTC", "PYTHONPATH": "/app", "LANG": "C.UTF-8"}
# What the platform baked at creation and what someone set by hand, two of them
# over an image default. None is re-derived by the recreate.
ON_PURPOSE = {
    "TEMPLATE_NAME": "github:org/repo", "AGENT_RUNTIME": "claude-code",
    "AGENT_RUNTIME_MODEL": "some-model", "TMPDIR": "/home/developer/scratch",
    "MY_SETTING": "a=b", "TZ": "Europe/Kyiv", "PYTHONPATH": "/app:/home/developer/lib",
}


class _Daemon:
    """The Docker daemon, as far as a recreate reaches it."""

    def __init__(self):
        self.tags: dict = {}
        self._containers: dict = {}
        self.images = SimpleNamespace(get=lambda ref: self.tags[ref])
        self.containers = SimpleNamespace(get=self._container, run=self.run)

    def build(self, image_id: str, env: dict):
        self.tags[TAG] = SimpleNamespace(id=image_id, labels={}, env=dict(env))

    def _container(self, name):
        try:
            return self._containers[name]
        except KeyError:
            raise docker.errors.NotFound(name) from None

    def run(self, image, command=None, *, name, labels, environment, **_kw):
        made_from = self.tags[image]
        container = SimpleNamespace(
            id=f"from-{made_from.id}", name=name, status="running", labels=labels, image=made_from,
            attrs={
                "Image": made_from.id,
                "Config": {"Image": image, "Labels": dict(labels),
                           "Env": [f"{k}={v}" for k, v in {**made_from.env, **environment}.items()]},
                "Mounts": [], "HostConfig": {},
            },
        )
        container.reload = lambda: None
        container.stop = lambda **_k: setattr(container, "status", "exited")
        container.start = lambda: setattr(container, "status", "running")
        container.remove = lambda **_k: self._containers.pop(name, None)
        self._containers[name] = container
        return container

    def create_agent(self, environment: dict):
        return self.run(TAG, name=f"agent-{AGENT}", environment={"AGENT_NAME": AGENT, **environment},
                        labels={"trinity.agent-name": AGENT, "trinity.ssh-port": "2231"})

    @property
    def agent(self):
        return self._containers[f"agent-{AGENT}"]

    @property
    def env(self) -> dict:
        return dict(pair.split("=", 1) for pair in self.agent.attrs["Config"]["Env"])


def _fake_db():
    db = MagicMock()
    for name in ("get_agent_subscription_id", "get_agent_github_pat", "get_git_config",
                 "get_guardrails_config", "get_resource_limits", "get_shared_folder_config",
                 "get_agent_ephemeral_info"):
        getattr(db, name).return_value = None
    for name in ("get_use_platform_api_key", "get_file_sharing_enabled", "get_git_auto_sync_enabled"):
        getattr(db, name).return_value = False
    db.get_public_mount_path.return_value = "/home/developer/public"
    db.get_agent_owner.return_value = {"owner_username": "owner"}
    db.deactivate_agent_mcp_keys.return_value = 0
    db.create_agent_mcp_api_key.return_value = SimpleNamespace(api_key="placeholder")
    db.get_volume_base_name.side_effect = lambda name: name
    db.get_read_only_mode.return_value = {"enabled": False}
    return db


@pytest.fixture
def daemon(monkeypatch):
    """An agent created on the old image, and the real lifecycle over it."""
    from services.agent_service import lifecycle as lc

    fake = _Daemon()
    for holder in (lc.containers_run, lc.get_agent_container):
        monkeypatch.setitem(holder.__globals__, "docker_client", fake)
    monkeypatch.setattr(lc, "db", _fake_db())
    monkeypatch.setattr(lc, "validate_base_image", lambda image: None)
    monkeypatch.setattr(lc, "reserve_port_for_recreate", lambda port: None)
    monkeypatch.setattr(lc, "get_agent_full_capabilities", lambda: False)
    monkeypatch.setattr(lc, "get_agent_default_resources", lambda: {"cpu": "2", "memory": "4g"})
    monkeypatch.setattr(lc, "apply_opencode_provider_env", lambda *a, **k: None)
    monkeypatch.setattr(lc, "_git_token_coverage", AsyncMock(return_value=False))
    monkeypatch.setattr(lc, "_apply_git_env_from_db", lambda *a, **k: None)
    monkeypatch.setattr(lc, "clear_agent_breakers", lambda name: None)
    from services import skill_gate_service
    monkeypatch.setattr(skill_gate_service, "spawn_gate_marker_sync", lambda *a, **k: None)

    fake.build("old", {**DEFAULTS, **OLD_FACTS})
    fake.create_agent(ON_PURPOSE)
    assert {k: fake.env[k] for k in OLD_FACTS} == OLD_FACTS
    return fake


# ---------------------------------------------------------------------------
# The ways a container is replaced
# ---------------------------------------------------------------------------

def _direct(monkeypatch, daemon):
    """Repository binding, and the system agent's key re-bake, call this."""
    from services.agent_service import lifecycle as lc
    asyncio.run(lc.recreate_container_with_updated_config(AGENT, daemon.agent, "owner"))


def _key_rotation(monkeypatch, daemon):
    from services import agent_mcp_key_service as keys
    asyncio.run(keys._recreate_with_env(AGENT, daemon.agent, {"TRINITY_MCP_API_KEY": "placeholder"}))


def _cold_start(monkeypatch, daemon):
    """Stop and start: only the image differs, so the real drift check decides."""
    from services.agent_service import lifecycle as lc

    for name in ("check_public_folder_mount_matches", "check_api_key_env_matches",
                 "check_github_pat_env_matches", "check_resource_limits_match",
                 "check_full_capabilities_match", "check_guardrails_env_matches",
                 "check_agent_auth_token_env_matches", "check_pull_mode_env_matches",
                 "check_agent_mcp_key_matches", "check_agent_name_env_matches",
                 "check_opencode_provider_env_matches"):
        monkeypatch.setattr(lc, name, lambda *a, **k: True)
    monkeypatch.setattr(lc, "check_shared_folder_mounts_match", AsyncMock(return_value=True))
    for name in ("wait_for_agent_ready", "inject_assigned_credentials",
                 "inject_assigned_skills", "remove_read_only_hooks"):
        monkeypatch.setattr(lc, name, AsyncMock(return_value={"status": "stubbed"}))
    from services import git_service, metric_registry, operator_resume_service
    monkeypatch.setattr(git_service, "spawn_git_remote_token_scrub", lambda *a, **k: None)
    monkeypatch.setattr(metric_registry, "spawn_refresh_from_running_agent", lambda *a, **k: None)
    monkeypatch.setattr(operator_resume_service, "spawn_pending_wakes", lambda *a, **k: None)

    daemon.agent.stop()
    result = asyncio.run(lc.start_agent_internal(AGENT))
    assert result["recreate_reason"] == "image_drift"


def _from_nothing(monkeypatch, daemon):
    """The rebuild of an agent whose container is gone (#1559): replays nothing."""
    from services.agent_service import lifecycle as lc

    monkeypatch.setattr(lc, "_read_template_yaml_from_volume", AsyncMock(return_value={}))
    monkeypatch.setattr(lc, "_apply_persisted_auth_env", lambda *a, **k: None)
    monkeypatch.setattr(lc, "require_model_source_loaded", lambda *a, **k: None)
    monkeypatch.setattr(lc, "get_next_available_port", lambda: 2245)
    daemon.agent.remove()
    asyncio.run(lc.recreate_missing_container(AGENT))


REPLAYING = [_direct, _key_rotation, _cold_start]


@pytest.mark.parametrize("replace", [*REPLAYING, _from_nothing])
def test_the_replacement_names_the_image_it_runs(monkeypatch, daemon, replace):
    daemon.build("new", {**DEFAULTS, **NEW_FACTS})
    replace(monkeypatch, daemon)

    assert daemon.agent.attrs["Image"] == "new", "the agent was not rebuilt on the new image"
    assert {k: daemon.env.get(k) for k in NEW_FACTS} == NEW_FACTS


@pytest.mark.parametrize("replace", REPLAYING)
def test_what_was_set_on_purpose_is_carried(monkeypatch, daemon, replace):
    daemon.build("new", {**DEFAULTS, **NEW_FACTS})
    replace(monkeypatch, daemon)

    assert daemon.agent.attrs["Image"] == "new", "the agent was not rebuilt on the new image"
    assert {k: daemon.env.get(k) for k in ON_PURPOSE} == ON_PURPOSE


def test_a_container_recreated_before_the_fix_is_corrected(monkeypatch, daemon):
    """It runs the new image under the old facts. Its next recreate, for any
    reason and with no newer image, puts them right."""
    daemon.build("new", {**DEFAULTS, **NEW_FACTS})
    daemon.agent.remove()
    daemon.create_agent({**ON_PURPOSE, **OLD_FACTS})
    assert daemon.env["TRINITY_BASE_VERSION"] == OLD_FACTS["TRINITY_BASE_VERSION"]

    _direct(monkeypatch, daemon)
    assert {k: daemon.env.get(k) for k in NEW_FACTS} == NEW_FACTS


def test_an_image_without_the_facts_leaves_none(monkeypatch, daemon):
    daemon.build("bare", DEFAULTS)
    _direct(monkeypatch, daemon)
    assert not set(OLD_FACTS) & set(daemon.env)


def test_every_build_argument_the_image_exports_is_an_image_fact():
    """An ENV filled from a build ARG differs per build by design. One added to
    the Dockerfile and not to the list is the same bug."""
    from services.agent_service.lifecycle import IMAGE_OWNED_ENV

    text = _DOCKERFILE.read_text()
    args = set(re.findall(r"^ARG\s+(\w+)", text, re.M))
    exported = {
        name for name, value in re.findall(r"^ENV\s+(\w+)=(.*)$", text, re.M)
        if args & set(re.findall(r"\$\{?(\w+)", value))
    }
    assert exported, "no ENV is filled from a build ARG any more: this check reads nothing"
    assert exported <= set(IMAGE_OWNED_ENV)
