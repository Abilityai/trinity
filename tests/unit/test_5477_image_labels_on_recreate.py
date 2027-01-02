"""#5477: a recreated agent reports the image it runs, not the one it replaced.

``recreate_container_with_updated_config`` copies the old container's labels. A
label passed at creation hides the image's label of the same name, so the copied
``trinity.claude-code-version`` stayed on every later container, and the backend
chose models for a Claude Code the agent no longer ran.

These tests replace the Docker daemon and nothing above it: the recreate, the
label copy, the folder provisioning and the readers are the production code. The
stand-in daemon merges labels as Docker does (the caller's win, the image's fill
in what the caller did not pass).
"""
from __future__ import annotations

import ast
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
os.environ.setdefault("TRINITY_DB_PATH", str(Path(tempfile.gettempdir()) / "trinity-5477.db"))
os.environ.setdefault("LOG_ARCHIVE_PATH", str(Path(tempfile.gettempdir()) / "trinity-5477-logs"))

import docker
import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = _ROOT / "src" / "backend"
_DOCKERFILE = _ROOT / "docker" / "base-image" / "Dockerfile"
TAG = "trinity-agent-base:latest"
AGENT = "scout"

CLI = "trinity.claude-code-version"
BASE = "trinity.base-image-version"
OPENCODE = "trinity.opencode-model-source"

# Versions no Dockerfile, VERSION file or catalog entry carries.
OLD_IMAGE = {BASE: "0.3.1", CLI: "2.1.201", OPENCODE: "old-build"}
NEW_IMAGE = {BASE: "0.4.7", CLI: "2.1.902", OPENCODE: "new-build"}
# Facts about the agent: a recreate must carry every one of them.
AGENT_LABELS = {
    "trinity.platform": "agent",
    "trinity.agent-name": AGENT,
    "trinity.ssh-port": "2231",
    "trinity.created": "2026-10-31T07:00:00Z",
    "trinity.template": "github:org/repo",
    "trinity.agent-runtime": "claude-code",
    "trinity.kind": "deployment",
    "trinity.spawned-by": "lead",
    "trinity.runtime-assumed": "true",
}


class _Daemon:
    """The Docker daemon, as far as a recreate reaches it."""

    def __init__(self):
        self.tags: dict = {}
        self._containers: dict = {}
        self.passed: list = []     # the labels each `containers.run` was given
        self.image_reads_fail = False
        self.images = SimpleNamespace(get=self._image)
        self.containers = SimpleNamespace(get=self._container, run=self.run)

    def build(self, image_id: str, labels: dict):
        self.tags[TAG] = SimpleNamespace(id=image_id, labels=dict(labels))

    def _image(self, ref):
        if self.image_reads_fail:
            raise docker.errors.APIError("image store unreadable")
        return self.tags[ref]

    def _container(self, name):
        try:
            return self._containers[name]
        except KeyError:
            raise docker.errors.NotFound(name) from None

    def run(self, image, command=None, *, name, labels, environment, **_kw):
        self.passed.append(dict(labels))
        made_from = self.tags[image]
        merged = {**made_from.labels, **labels}
        container = SimpleNamespace(
            id=f"c{len(self.passed)}", name=name, status="running", labels=merged, image=made_from,
            attrs={
                "Image": made_from.id,
                "Config": {"Image": image, "Labels": merged,
                           "Env": [f"{k}={v}" for k, v in environment.items()]},
                "Mounts": [], "HostConfig": {},
            },
        )
        container.reload = lambda: None
        container.stop = lambda **_k: setattr(container, "status", "exited")
        container.start = lambda: setattr(container, "status", "running")
        container.remove = lambda **_k: self._containers.pop(name, None)
        self._containers[name] = container
        return container

    @property
    def agent(self):
        return self._containers[f"agent-{AGENT}"]


def _fake_db():
    db = MagicMock()
    db.get_agent_subscription_id.return_value = None
    db.get_use_platform_api_key.return_value = False
    db.get_agent_github_pat.return_value = None
    db.get_git_config.return_value = None
    db.get_guardrails_config.return_value = None
    db.get_resource_limits.return_value = None
    db.get_shared_folder_config.return_value = None
    db.get_file_sharing_enabled.return_value = False
    db.get_public_mount_path.return_value = "/home/developer/public"
    db.get_agent_ephemeral_info.return_value = None
    db.get_agent_owner.return_value = {"owner_username": "owner"}
    db.deactivate_agent_mcp_keys.return_value = 0
    db.create_agent_mcp_api_key.return_value = SimpleNamespace(api_key="placeholder")
    db.get_volume_base_name.side_effect = lambda name: name
    db.get_git_auto_sync_enabled.return_value = False
    db.get_read_only_mode.return_value = {"enabled": False}
    return db


@pytest.fixture
def daemon(monkeypatch):
    """An agent created on the old image, and the real lifecycle over it."""
    from services import docker_service
    from services.agent_service import lifecycle as lc

    fake = _Daemon()
    for holder in (lc.containers_run, lc.image_get, lc.get_agent_container,
                   docker_service.get_agent_claude_code_version):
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

    fake.build("sha256:old", OLD_IMAGE)
    fake.run(TAG, name=f"agent-{AGENT}", labels=AGENT_LABELS, environment={"AGENT_NAME": AGENT})
    assert fake.agent.labels[CLI] == OLD_IMAGE[CLI]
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
    """The rebuild of an agent whose container is gone (#1559)."""
    from services.agent_service import lifecycle as lc

    monkeypatch.setattr(lc, "_read_template_yaml_from_volume", AsyncMock(return_value={}))
    monkeypatch.setattr(lc, "_apply_persisted_auth_env", lambda *a, **k: None)
    monkeypatch.setattr(lc, "require_model_source_loaded", lambda *a, **k: None)
    monkeypatch.setattr(lc, "get_next_available_port", lambda: 2245)
    daemon.agent.remove()
    asyncio.run(lc.recreate_missing_container(AGENT))


REPLACE = [_direct, _key_rotation, _cold_start, _from_nothing]


@pytest.mark.parametrize("replace", REPLACE)
def test_the_replacement_reports_the_new_image(monkeypatch, daemon, replace):
    from services import docker_service

    daemon.build("sha256:new", NEW_IMAGE)
    replace(monkeypatch, daemon)

    assert daemon.agent.attrs["Image"] == "sha256:new", "the agent was not rebuilt on the new image"
    assert docker_service.get_agent_claude_code_version(AGENT) == NEW_IMAGE[CLI]
    assert {k: daemon.agent.labels.get(k) for k in NEW_IMAGE} == NEW_IMAGE
    assert docker_service.get_agent_status_from_container(daemon.agent).base_image_version == NEW_IMAGE[BASE]


def test_the_replacement_gets_the_default_its_claude_code_can_run(monkeypatch, daemon):
    """What the label is for. The code default needs a Claude Code the old image
    did not have; after the rebuild the agent must stop being stepped down."""
    from services import agent_model_service as ams
    from services import model_catalog

    default = next(m for m in model_catalog.MODEL_CATALOG if m.id == "claude-opus-5-6")
    assert not model_catalog.claude_code_can_run(default.id, OLD_IMAGE[CLI])
    settings = SimpleNamespace(get_platform_default_model=lambda runtime=None: default.id,
                               platform_default_model_is_saved=lambda: False)

    def resolved():
        return ams.resolve_default_model(
            AGENT, runtime="claude-code", settings=settings,
            db_ops=SimpleNamespace(get_default_model_raw=lambda name: None)).model

    assert resolved() == model_catalog.OLD_CLI_DEFAULT_MODEL
    daemon.build("sha256:new", NEW_IMAGE)
    _direct(monkeypatch, daemon)
    assert resolved() == default.id


def test_it_stays_right_on_every_later_recreate(monkeypatch, daemon):
    for n in (1, 2, 3):
        image = {BASE: f"0.5.{n}", CLI: f"2.1.91{n}", OPENCODE: f"build-{n}"}
        daemon.build(f"sha256:{n}", image)
        _direct(monkeypatch, daemon)
        assert {k: daemon.agent.labels.get(k) for k in image} == image


def test_a_container_recreated_before_the_fix_is_corrected(monkeypatch, daemon):
    """It runs the new image under the old labels. Its next recreate, for any
    reason and with no newer image, puts the label right."""
    daemon.build("sha256:new", NEW_IMAGE)
    daemon.agent.remove()
    daemon.run(TAG, name=f"agent-{AGENT}", labels={**AGENT_LABELS, **OLD_IMAGE}, environment={})
    assert daemon.agent.labels[CLI] == OLD_IMAGE[CLI]

    _direct(monkeypatch, daemon)
    assert {k: daemon.agent.labels.get(k) for k in NEW_IMAGE} == NEW_IMAGE


def test_a_rollback_to_an_image_without_the_labels_leaves_none(monkeypatch, daemon):
    """Absent means "not proven" to every reader. A carried value would claim a
    capability the running image does not have."""
    from services import docker_service

    daemon.build("sha256:older", {})
    _direct(monkeypatch, daemon)

    assert not set(OLD_IMAGE) & set(daemon.agent.labels)
    assert docker_service.get_agent_claude_code_version(AGENT) is None


def test_an_image_docker_cannot_describe_does_not_bring_the_old_value_back(monkeypatch, daemon):
    daemon.build("sha256:new", NEW_IMAGE)
    daemon.image_reads_fail = True
    _direct(monkeypatch, daemon)
    assert {k: daemon.agent.labels.get(k) for k in NEW_IMAGE} == NEW_IMAGE


def test_everything_about_the_agent_itself_is_carried(monkeypatch, daemon):
    daemon.build("sha256:new", NEW_IMAGE)
    _direct(monkeypatch, daemon)
    assert {k: daemon.agent.labels.get(k) for k in AGENT_LABELS} == AGENT_LABELS


# ---------------------------------------------------------------------------
# Creation: the same rule
# ---------------------------------------------------------------------------

def test_a_new_agent_reports_the_image_it_was_created_from(monkeypatch, daemon):
    """Not the version of the backend that created it: after an update that did
    not rebuild the image, the two differ."""
    from models import AgentConfig
    from services import docker_service
    from services.agent_service import crud

    monkeypatch.setitem(crud.containers_run.__globals__, "docker_client", daemon)
    monkeypatch.setattr(crud, "get_agent_full_capabilities", lambda: False)
    daemon.agent.remove()
    config = AgentConfig(name=AGENT, template="github:org/repo", port=2230, base_image=TAG,
                         resources={"cpu": "2", "memory": "4g"})
    user = SimpleNamespace(agent_name=None, username="owner")
    asyncio.run(crud._create_agent_container(config, {}, {}, user, None))

    assert {k: daemon.agent.labels.get(k) for k in OLD_IMAGE} == OLD_IMAGE
    assert docker_service.get_agent_status_from_container(daemon.agent).base_image_version == OLD_IMAGE[BASE]


# ---------------------------------------------------------------------------
# The list of names, held to the image
# ---------------------------------------------------------------------------

def test_every_label_the_base_image_sets_is_left_to_the_image():
    """A label added to the Dockerfile and not to the list is the same bug."""
    from services.agent_service.lifecycle import IMAGE_OWNED_LABELS

    lines = re.findall(r"^\s*LABEL\s+(.*)$", _DOCKERFILE.read_text(), re.M | re.I)
    names = [re.match(r"([\w.-]+)=(\"[^\"]*\"|\S+)\s*$", line) for line in lines]
    assert lines and all(names), f"one `LABEL name=value` per line, so this can read them: {lines}"
    assert {m.group(1) for m in names} == set(IMAGE_OWNED_LABELS)


def _image_label_writes(source: str, names) -> list:
    """Where ``source`` puts one of ``names`` into a dict: a key in a literal or
    an assignment to a subscript. Reading one is not a write."""
    found = []
    for node in ast.walk(ast.parse(source)):
        keys = []
        if isinstance(node, ast.Dict):
            keys = node.keys
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            keys = [node.slice]
        found += [(key.lineno, key.value) for key in keys
                  if isinstance(key, ast.Constant) and key.value in names]
    return found


def test_no_backend_code_writes_a_label_the_image_owns():
    """Every create site builds its own label dict, the system agent's included."""
    from services.agent_service.lifecycle import IMAGE_OWNED_LABELS

    assert _image_label_writes(f"d = {{{BASE!r}: 1}}\nd[{CLI!r}] = 2\nx = d[{CLI!r}]",
                               IMAGE_OWNED_LABELS) == [(1, BASE), (2, CLI)]
    writes = {
        str(path.relative_to(_BACKEND)): hits
        for path in sorted(_BACKEND.rglob("*.py"))
        if "enterprise" not in path.relative_to(_BACKEND).parts
        and (hits := _image_label_writes(path.read_text(encoding="utf-8"), IMAGE_OWNED_LABELS))
    }
    assert not writes, f"the image sets these; passing one hides the image's value: {writes}"
