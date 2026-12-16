"""A `github:` template's `runtime:` block decides the agent's container (#4723).

Creating an agent from `github:owner/repo` read the template for schedules,
plugins, metrics, skills and the declared model, and never for its runtime. The
container started as Claude Code with no model whatever the template declared:
a Gemini, Codex or OpenCode template got the wrong runtime, a Claude one chatted
on the CLI default while its backend turns ran on the declared model, and
container recovery (which did read the block) could bring the same agent back on
a different runtime.

One reader, `utils/template_runtime.py::template_runtime`, now serves the `local:` create, the
`github:` create (its copy variant too) and recovery. The create tests below run
the real `_resolve_template` and read the result off the container environment
the create site of `container_env.build_agent_env` produces (#3633).
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

_BACKEND_STR = str(Path(__file__).resolve().parents[2] / "src" / "backend")
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)

from db_harness import db_backend  # noqa: E402,F401

pytestmark = pytest.mark.unit

AGENT = "agent-1"
CLAUDE_MODEL = "claude-opus-5-5"


def _crud():
    pytest.importorskip("docker", reason="backend venv required (crud imports docker)")
    from services.agent_service import crud

    return crud


def _user():
    from models import User

    return User(id=1, username="owner", role="creator")


def _config(**kw):
    from models import AgentConfig

    return AgentConfig(name=AGENT, agent_type="assistant", **kw)


def _container_env(crud, monkeypatch, config) -> tuple:
    """What the created container is told: `(AGENT_RUNTIME, AGENT_RUNTIME_MODEL)`."""
    # #3633: the env is built once in container_env; drive the create site's adapter.
    from services.agent_service import container_env

    monkeypatch.setattr(container_env, "get_anthropic_api_key", lambda: "")
    monkeypatch.setattr(container_env, "derive_agent_token", lambda name: "tok")
    monkeypatch.setattr(container_env, "get_opencode_provider_env", lambda: {})
    ctx = container_env.context_for_create(
        config, mcp_key=None, mcp_url="", subscription_id=None, subscription_token=None,
        git=container_env.GitEnvInputs(),
    )
    env = container_env.build_agent_env(ctx)
    return env["AGENT_RUNTIME"], env["AGENT_RUNTIME_MODEL"]


def _github_create(crud, monkeypatch, template, *, reason=None, **config_kw):
    """Run the real `github:` branch of `_resolve_template` over `template`."""

    async def _passthrough_fork(config, user, gh, repo, pat, tier, branch, **_):
        return repo, pat, tier, None

    async def _ok(*a, **k):
        return None

    async def _instance(*a, **k):
        return None, None

    monkeypatch.setattr(
        crud, "_resolve_github_repo_and_pat",
        lambda *a, **k: (None, "owner/repo", "pat", "per_user"),
    )
    monkeypatch.setattr(crud, "_apply_fork_to_own", _passthrough_fork)
    monkeypatch.setattr(crud, "_validate_github_access", _ok)
    from unit._offline_network import stub_github_reads
    stub_github_reads(monkeypatch, crud, ref_probe=True)
    monkeypatch.setattr(crud, "_reserve_git_instance", _instance)
    monkeypatch.setattr(
        crud, "fetch_template_metadata_result_for_create",
        lambda repo, pat=None, ref=None: (template, reason),
    )
    config = _config(template="github:owner/repo", **config_kw)
    tr = asyncio.run(crud._resolve_template(config, _user()))
    return config, tr


def _local_create(crud, monkeypatch, tmp_path, template, **config_kw):
    template_dir = tmp_path / "demo"
    template_dir.mkdir(exist_ok=True)
    (template_dir / "template.yaml").write_text(yaml.safe_dump(template))
    monkeypatch.setattr(crud, "_resolve_local_template_dir", lambda name: template_dir)
    config = _config(template="local:demo", **config_kw)
    tr = asyncio.run(crud._resolve_template(config, _user()))
    return config, tr


def _validated(crud, config):
    """The check `create_agent_internal` runs once the template is resolved."""
    crud._check_runtime(config)
    return config


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("template,expected", [
    ({"runtime": {"type": "gemini-cli", "model": "gemini-3-pro"}}, ("gemini-cli", "gemini-3-pro")),
    ({"runtime": {"type": "codex"}}, ("codex", None)),
    ({"runtime": {"model": CLAUDE_MODEL}}, (None, CLAUDE_MODEL)),
    ({"runtime": "codex"}, ("codex", None)),
    ({"runtime": {"type": "  OpenCode ", "model": " anthropic/claude-sonnet-5 "}},
     ("OpenCode", "anthropic/claude-sonnet-5")),
    ({}, (None, None)),
    ({"name": "scout"}, (None, None)),
    ({"runtime": None}, (None, None)),
    ({"runtime": {}}, (None, None)),
    ({"runtime": {"type": "", "model": "   "}}, (None, None)),
    ({"runtime": {"type": 5, "model": ["x"]}}, (None, None)),
    ({"runtime": ["codex"]}, (None, None)),
    (None, (None, None)),
    ("codex", (None, None)),
    ([], (None, None)),
])
def test_what_a_template_declares(template, expected):
    from utils.template_runtime import template_runtime

    assert template_runtime(template) == expected


# ---------------------------------------------------------------------------
# The `github:` create
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("runtime,model", [
    ("gemini-cli", "gemini-3-pro"),
    ("codex", "gpt-5.5-codex"),
    ("opencode", "ollama/qwen3.6:27b"),
])
def test_a_github_template_decides_the_containers_runtime_and_model(
    db_backend, monkeypatch, runtime, model,  # noqa: F811
):
    """The bug: this container was `claude-code` with no model."""
    crud = _crud()
    config, _ = _github_create(crud, monkeypatch, {"runtime": {"type": runtime, "model": model}})

    assert _container_env(crud, monkeypatch, _validated(crud, config)) == (runtime, model)


def test_a_github_claude_template_gives_the_container_its_declared_model(
    db_backend, monkeypatch,  # noqa: F811
):
    """Chat starts from the container's model and backend turns from the stored
    one, which is seeded from the same declaration: one agent, one model."""
    crud = _crud()
    config, tr = _github_create(crud, monkeypatch, {"runtime": {"model": CLAUDE_MODEL}})

    assert _container_env(crud, monkeypatch, _validated(crud, config)) == ("claude-code", CLAUDE_MODEL)
    assert tr.declared_model == CLAUDE_MODEL


def test_a_bare_string_runtime_is_the_type(db_backend, monkeypatch):  # noqa: F811
    crud = _crud()
    config, _ = _github_create(crud, monkeypatch, {"runtime": "codex"})

    assert _container_env(crud, monkeypatch, _validated(crud, config)) == ("codex", "")


@pytest.mark.parametrize("template", [{}, {"name": "scout"}, {"runtime": None}, {"runtime": {}}])
def test_a_github_template_with_no_runtime_block_behaves_as_before(
    db_backend, monkeypatch, template,  # noqa: F811
):
    crud = _crud()
    config, _ = _github_create(crud, monkeypatch, template)

    assert _container_env(crud, monkeypatch, _validated(crud, config)) == ("claude-code", "")


def test_an_unreadable_github_template_sets_neither(db_backend, monkeypatch):  # noqa: F811
    """One read decides both, so a failed read never leaves a model without
    its runtime."""
    crud = _crud()
    config, _ = _github_create(crud, monkeypatch, {}, reason="HTTP 503")

    # Neither is the template's: the runtime is the instance default, which the
    # check resolves before anything is reserved (trinity-enterprise#1383).
    assert (config.runtime, config.runtime_model) == ("claude-code", None)
    assert config._runtime_from_template is False
    assert _container_env(crud, monkeypatch, _validated(crud, config)) == ("claude-code", "")


def test_what_the_template_does_not_declare_keeps_the_requests_value(
    db_backend, monkeypatch,  # noqa: F811
):
    crud = _crud()
    config, _ = _github_create(
        crud, monkeypatch, {"runtime": {"type": "gemini-cli"}}, runtime_model="gemini-3-flash",
    )

    assert _container_env(crud, monkeypatch, _validated(crud, config)) == ("gemini-cli", "gemini-3-flash")


def test_the_template_wins_over_the_request(db_backend, monkeypatch):  # noqa: F811
    """As on the `local:` path."""
    crud = _crud()
    config, _ = _github_create(
        crud, monkeypatch, {"runtime": {"type": "codex", "model": "gpt-5.5-codex"}},
        runtime="gemini-cli", runtime_model="gemini-3-pro",
    )

    assert _container_env(crud, monkeypatch, _validated(crud, config)) == ("codex", "gpt-5.5-codex")


def test_a_mixed_case_runtime_reaches_the_container_lowercased(db_backend, monkeypatch):  # noqa: F811
    crud = _crud()
    config, _ = _github_create(crud, monkeypatch, {"runtime": {"type": "Codex"}})

    assert _container_env(crud, monkeypatch, _validated(crud, config))[0] == "codex"


# ---------------------------------------------------------------------------
# An invalid declaration is refused as a `local:` one is
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("template", [
    {"runtime": {"type": "not-a-runtime"}},
    {"runtime": {"type": "opencode", "model": "qwen3.6"}},          # no provider prefix
    {"runtime": {"type": "opencode", "model": "bad provider/x"}},
])
def test_an_invalid_runtime_from_github_is_refused_like_a_local_one(
    db_backend, monkeypatch, tmp_path, template,  # noqa: F811
):
    from fastapi import HTTPException

    crud = _crud()
    with pytest.raises(HTTPException) as github_refusal:
        _github_create(crud, monkeypatch, template)
    from_local, _ = _local_create(crud, monkeypatch, tmp_path, template)
    with pytest.raises(HTTPException) as local_refusal:
        _validated(crud, from_local)

    assert github_refusal.value.status_code == local_refusal.value.status_code == 400
    assert github_refusal.value.detail == local_refusal.value.detail


@pytest.mark.parametrize("template", [
    {"runtime": {"type": "gemni-cli"}},
    {"runtime": {"type": "opencode", "model": "qwen3.6"}},
])
@pytest.mark.parametrize("fork", [False, True])
def test_a_bad_github_runtime_is_refused_before_anything_is_reserved(
    db_backend, monkeypatch, template, fork,  # noqa: F811
):
    """Through `create_agent_internal`. The 400 used to come after the fork and
    the `agent_git_config` reservation, before the rollback handles exist: the
    row stayed, and the next create under that name failed on it."""
    from unittest.mock import AsyncMock, MagicMock

    from fastapi import HTTPException
    from models import ForkToOwnRequest

    crud = _crud()
    for name in ("_apply_ephemeral_pregates", "_check_name_availability", "clear_agent_breakers",
                 "_enforce_role_quota", "validate_base_image"):
        monkeypatch.setattr(crud, name, lambda *a, **k: None)
    monkeypatch.setattr(crud.template_source_policy, "enforce", AsyncMock())
    monkeypatch.setattr(crud, "_guard_leftover_workspace_volume", AsyncMock())
    monkeypatch.setattr(crud, "_validate_github_access", AsyncMock())
    from unit._offline_network import stub_github_reads
    stub_github_reads(monkeypatch, crud, ref_probe=True)
    monkeypatch.setattr(
        crud, "_resolve_github_repo_and_pat",
        lambda *a, **k: (None, "owner/repo", "pat", "per_user"),
    )
    monkeypatch.setattr(
        crud, "fetch_template_metadata_result_for_create",
        lambda repo, pat=None, ref=None: (template, None),
    )
    forked = AsyncMock(side_effect=AssertionError("the template was forked"))
    monkeypatch.setattr(crud, "fork_template_to_own_repo", forked)
    monkeypatch.setattr(crud, "_apply_fork_to_own", AsyncMock(wraps=crud._apply_fork_to_own))
    reserve = AsyncMock(return_value=("id", "branch"))
    monkeypatch.setattr(crud.git_service, "reserve_and_generate_instance_id", reserve)
    created = MagicMock()
    monkeypatch.setattr(crud.db, "create_git_config", created)

    extra = {"fork_to_own": ForkToOwnRequest(destination_repo="owner/mine", github_pat="pat")} if fork else {}
    config = _config(template="github:owner/repo", **extra)
    with pytest.raises(HTTPException) as refusal:
        asyncio.run(crud.create_agent_internal(config, _user(), None))

    assert refusal.value.status_code == 400
    assert "untime" in str(refusal.value.detail) or "model" in str(refusal.value.detail)
    crud._apply_fork_to_own.assert_not_awaited()
    forked.assert_not_awaited()
    reserve.assert_not_awaited()
    created.assert_not_called()


# ---------------------------------------------------------------------------
# One template, one runtime, whichever path reads it
# ---------------------------------------------------------------------------

_TEMPLATES = [
    {"runtime": {"type": "gemini-cli", "model": "gemini-3-pro"}},
    {"runtime": {"type": "Codex"}},
    {"runtime": {"type": "opencode", "model": "anthropic/claude-sonnet-5"}},
    {"runtime": {"model": CLAUDE_MODEL}},
    {"runtime": "codex"},
    {"runtime": {"type": None, "model": None}},
    {"name": "scout"},
    {},
]


@pytest.mark.parametrize("template", _TEMPLATES)
def test_create_and_recovery_give_the_same_container(db_backend, monkeypatch, tmp_path, template):  # noqa: F811
    """Recovery rebuilds the container from the template on the volume. It must
    come back as it was created, from `github:` and from `local:` alike."""
    from services.agent_service.lifecycle import recovered_runtime

    crud = _crud()
    from_github, _ = _github_create(crud, monkeypatch, template)
    from_local, _ = _local_create(crud, monkeypatch, tmp_path, template)
    recovered = recovered_runtime(template)

    assert _container_env(crud, monkeypatch, _validated(crud, from_github)) == recovered
    assert _container_env(crud, monkeypatch, _validated(crud, from_local)) == recovered


def test_recovery_of_an_unreadable_template_is_the_default():
    from services.agent_service.lifecycle import recovered_runtime

    assert recovered_runtime({}) == ("claude-code", "")
    assert recovered_runtime(None) == ("claude-code", "")


# ---------------------------------------------------------------------------
# A copy of a `github:` source is a `github:` create too
# ---------------------------------------------------------------------------

def _copy_create(crud, monkeypatch, tmp_path, template):
    from services.agent_service import snapshot_import

    if template is not None:
        (tmp_path / "template.yaml").write_text(
            template if isinstance(template, str) else yaml.safe_dump(template))
    staged = snapshot_import.SnapshotStaging(
        staging_dir=str(tmp_path), source_repo="owner/repo",
        source_branch="main", head_sha="s", file_count=1,
    )

    async def _stage(repo, branch, pat):
        return staged

    monkeypatch.setattr(crud, "get_github_template", lambda lookup: None)
    monkeypatch.setattr(crud, "resolve_github_pat", lambda owner_id=None: ("", "none"))
    monkeypatch.setattr(crud.snapshot_import, "stage_github_snapshot", _stage)
    config = _config(template="github:owner/repo", import_intent="copy")
    tr = asyncio.run(crud._resolve_template(config, _user()))
    return config, tr


def test_a_copied_github_source_keeps_its_runtime_and_model(db_backend, monkeypatch, tmp_path):  # noqa: F811
    crud = _crud()
    config, tr = _copy_create(
        crud, monkeypatch, tmp_path, {"runtime": {"type": "gemini-cli", "model": "gemini-3-pro"}})

    assert tr.copy_snapshot is not None
    assert _container_env(crud, monkeypatch, _validated(crud, config)) == ("gemini-cli", "gemini-3-pro")


def test_a_copied_claude_source_seeds_its_declared_model(db_backend, monkeypatch, tmp_path):  # noqa: F811
    crud = _crud()
    config, tr = _copy_create(crud, monkeypatch, tmp_path, {"runtime": {"model": CLAUDE_MODEL}})

    assert tr.declared_model == CLAUDE_MODEL
    assert _container_env(crud, monkeypatch, _validated(crud, config)) == ("claude-code", CLAUDE_MODEL)


@pytest.mark.parametrize("template", [None, "runtime: [unclosed", "- just\n- a list\n"])
def test_a_copied_source_with_no_readable_template_is_the_default(
    db_backend, monkeypatch, tmp_path, template,  # noqa: F811
):
    crud = _crud()
    config, tr = _copy_create(crud, monkeypatch, tmp_path, template)

    assert tr.declared_model is None
    assert _container_env(crud, monkeypatch, _validated(crud, config)) == ("claude-code", "")


# ---------------------------------------------------------------------------
# A model a person picked is not reverted once the container carries one
# ---------------------------------------------------------------------------

class _ModelStore:
    """The two calls the boot fill makes, over a dict."""

    def __init__(self, stored):
        self.stored = dict(stored)
        self.writes = []

    def get_default_models_raw(self, names):
        return {n: self.stored.get(n) for n in names}

    def set_default_model_if(self, name, expected, model):
        self.writes.append((name, expected, model))
        if self.stored.get(name) != expected:
            return False
        self.stored[name] = model
        return True


def _boot_fill(store, env_models):
    from services.agent_model_seed import fill_blank_default_models

    async def _no_template(name):
        raise AssertionError("a container that carries a model needs no template read")

    async def _no_live(name):
        raise AssertionError("a container that carries a model needs no live read")

    return asyncio.run(fill_blank_default_models(
        db_ops=store,
        list_agents=lambda: [(n, "claude-code", "running") for n in env_models],
        read_env_model=lambda name: env_models[name],
        read_template=_no_template,
        read_live_model=_no_live,
    ))


def test_a_settings_pick_survives_a_restart_once_the_container_carries_a_model():
    """After this fix a `github:` agent's container env names the template's
    model. The boot pass reads that env, and it must still fill blanks only."""
    store = _ModelStore({"picked": "claude-sonnet-4-6"})

    counts = _boot_fill(store, {"picked": CLAUDE_MODEL})

    assert store.stored["picked"] == "claude-sonnet-4-6"
    assert store.writes == []
    assert counts["blank"] == 0


def test_an_agent_with_no_stored_model_is_filled_from_the_container():
    store = _ModelStore({})

    counts = _boot_fill(store, {"fresh": CLAUDE_MODEL})

    assert store.stored["fresh"] == CLAUDE_MODEL
    assert store.writes == [("fresh", None, CLAUDE_MODEL)]
    assert counts["filled"] == 1


def test_the_create_seed_never_replaces_a_stored_model():
    from services.agent_model_seed import seed_default_model

    store = _ModelStore({AGENT: "claude-sonnet-4-6"})

    assert seed_default_model(AGENT, CLAUDE_MODEL, "claude-code", db_ops=store) is False
    assert store.stored[AGENT] == "claude-sonnet-4-6"
