"""#4922 — a new Claude Code agent that names no model starts on Claude Opus 5.5.

Only new agents move. The platform default (`PLATFORM_DEFAULT_MODEL_VALUE`)
stays where it is, so an existing agent with no model of its own keeps running
on it after the upgrade. At creation, when neither the request nor the template
names a model, `agent_model_seed.new_agent_model` answers `claude-opus-5-5` and
the create seed writes it into `agent_ownership.default_model`, the column
every turn that names no model reads first (chat, schedule, event, wake).

Nothing is written, and the agent follows the platform default as before, when:

* an admin saved a platform default (their choice wins);
* the agent's Claude Code cannot be shown to run the model (an older or
  unlabelled base image), so it never starts failing `model_unsupported`;
* the agent runs another runtime.

Harness: the real `_register_agent` over the unit SQLite's `agent_ownership`
(the `test_4442_wake_model.py` shape), then the real resolver on the stored row.

Module under test: src/backend/services/agent_model_seed.py,
src/backend/services/agent_service/crud.py.
Related flow: docs/memory/feature-flows/model-selection.md
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from services import agent_model_seed, model_catalog
from services import settings_service as ss

pytestmark = pytest.mark.unit

OPUS = "claude-opus-5-5"
PLATFORM = ss.PLATFORM_DEFAULT_MODEL_VALUE
CURRENT_CLI = "2.1.355"


@pytest.fixture()
def ops(tmp_path, monkeypatch):
    db_file = tmp_path / "trinity-4922.db"
    monkeypatch.setenv("TRINITY_DB_PATH", str(db_file))
    import db.connection as conn_mod
    monkeypatch.setattr(conn_mod, "DB_PATH", str(db_file))
    from db.engine import get_engine
    from db.tables import agent_ownership, metadata
    metadata.create_all(get_engine(), tables=[agent_ownership])
    from sqlalchemy import insert
    with get_engine().begin() as conn:
        for name in ("fresh", "existing"):
            conn.execute(insert(agent_ownership).values(agent_name=name, owner_id=1))
    from db.agents import AgentOperations
    return AgentOperations.__new__(AgentOperations)


def _settings(saved: bool = False, value: str = PLATFORM):
    return SimpleNamespace(get_platform_default_model=lambda runtime=None: value,
                           platform_default_model_is_saved=lambda: saved)


def _register(ops, monkeypatch, *, runtime_model=None, runtime="claude-code", declared=None,
              saved=False, cli=CURRENT_CLI, ephemeral=None):
    """The real registration step for agent `fresh`, with the two facts the
    new-agent rule reads (the saved-default flag, the container's Claude Code
    version) supplied."""
    from services.agent_service import crud
    monkeypatch.setattr(agent_model_seed, "_platform_default_is_saved", lambda: saved)
    monkeypatch.setattr(agent_model_seed, "_claude_code_version_of",
                        cli if callable(cli) else (lambda name: cli))
    config = SimpleNamespace(name="fresh", runtime_model=runtime_model, runtime=runtime,
                             ephemeral=ephemeral, display_label=None)
    user = SimpleNamespace(agent_name=None, username="owner", id=1)
    fake_db = MagicMock()
    fake_db.set_default_model_if.side_effect = ops.set_default_model_if
    fake_db.grant_default_permissions.return_value = 0
    with patch.object(crud, "db", fake_db), \
            patch.object(crud, "get_agent_default_require_email", lambda: True):
        crud._register_agent(config, user, {}, None, None, declared_model=declared)


def _turn_model(ops, name, *, saved=False, value=PLATFORM, cli=CURRENT_CLI):
    """What a turn that names no model runs on, by the real resolver."""
    from services.agent_model_service import resolve_default_model
    return resolve_default_model(name, runtime="claude-code", db_ops=ops,
                                 settings=_settings(saved, value),
                                 cli_version=lambda n: cli).model


# --------------------------------------------------------------------------- #
# The new agent
# --------------------------------------------------------------------------- #
def test_a_new_agent_that_names_no_model_runs_on_opus(ops, monkeypatch):
    _register(ops, monkeypatch)
    assert ops.get_default_model_raw("fresh") == OPUS
    assert _turn_model(ops, "fresh") == OPUS


def test_chat_sends_the_seeded_model_as_the_agents_own(ops, monkeypatch):
    """Chat sends a model only when it is the agent's own (`SOURCE_AGENT`);
    a platform-default answer leaves the container on its own fallback."""
    from services.agent_model_service import SOURCE_AGENT, resolve_default_model
    _register(ops, monkeypatch)
    resolved = resolve_default_model("fresh", runtime="claude-code", db_ops=ops,
                                     settings=_settings(), cli_version=lambda n: CURRENT_CLI)
    assert (resolved.model, resolved.source) == (OPUS, SOURCE_AGENT)


def test_an_existing_agent_with_no_model_stays_on_the_platform_default(ops, monkeypatch):
    """Only the agent being created is written. The platform default itself
    did not move, so the fleet's spend does not rise on upgrade."""
    _register(ops, monkeypatch)
    assert ops.get_default_model_raw("existing") is None
    assert _turn_model(ops, "existing") == PLATFORM
    assert PLATFORM != OPUS


# --------------------------------------------------------------------------- #
# What still wins
# --------------------------------------------------------------------------- #
def test_a_model_the_template_declares_wins(ops, monkeypatch):
    _register(ops, monkeypatch, declared="claude-haiku-5-5")
    assert ops.get_default_model_raw("fresh") == "claude-haiku-5-5"


def test_a_model_named_on_the_create_request_wins(ops, monkeypatch):
    _register(ops, monkeypatch, runtime_model="claude-sonnet-5-5", declared="claude-haiku-5-5")
    assert ops.get_default_model_raw("fresh") == "claude-sonnet-5-5"


def test_a_model_another_writer_stored_is_left_alone(ops, monkeypatch):
    ops.set_default_model("fresh", "claude-fable-5-2")
    _register(ops, monkeypatch)
    assert ops.get_default_model_raw("fresh") == "claude-fable-5-2"


def test_an_admins_saved_platform_default_is_kept(ops, monkeypatch):
    """A saved default is the admin's choice for agents with no model of their
    own: nothing is written, and the new agent runs on it."""
    _register(ops, monkeypatch, saved=True)
    assert ops.get_default_model_raw("fresh") is None
    assert _turn_model(ops, "fresh", saved=True, value="claude-haiku-5-5") == "claude-haiku-5-5"


# --------------------------------------------------------------------------- #
# An agent whose Claude Code cannot run it
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("cli", [None, "", "2.1.279", "not-a-version"],
                         ids=["no-label", "blank", "one-below-the-minimum", "unparseable"])
def test_an_agent_whose_claude_code_is_not_shown_to_run_opus_is_not_seeded(ops, monkeypatch, cli):
    """An older or unlabelled base image: nothing is written, so the agent
    takes the platform-default rung and its step-down to
    `OLD_CLI_DEFAULT_MODEL`, never `model_unsupported`."""
    _register(ops, monkeypatch, cli=cli)
    assert ops.get_default_model_raw("fresh") is None
    assert _turn_model(ops, "fresh", cli=cli) == model_catalog.OLD_CLI_DEFAULT_MODEL


def test_the_minimum_claude_code_itself_is_enough(ops, monkeypatch):
    entry = next(m for m in model_catalog.MODEL_CATALOG if m.id == OPUS)
    assert entry.min_claude_code and entry.min_claude_code != CURRENT_CLI
    _register(ops, monkeypatch, cli=entry.min_claude_code)
    assert ops.get_default_model_raw("fresh") == OPUS


def test_a_version_read_that_raises_seeds_nothing_and_does_not_fail_the_create(ops, monkeypatch):
    def boom(name):
        raise RuntimeError("docker gone")

    _register(ops, monkeypatch, cli=boom)
    assert ops.get_default_model_raw("fresh") is None


def test_a_saved_default_read_that_raises_seeds_nothing(ops, monkeypatch):
    """Whether an admin chose a default could not be read: do not override a
    choice that may exist."""
    def boom():
        raise RuntimeError("settings unreadable")

    monkeypatch.setattr(agent_model_seed, "_claude_code_version_of", lambda name: CURRENT_CLI)
    monkeypatch.setattr(agent_model_seed, "_platform_default_is_saved", boom)
    assert agent_model_seed.new_agent_model("fresh", "claude-code") is None


# --------------------------------------------------------------------------- #
# Other runtimes
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("runtime", ["opencode", "codex", "gemini"])
def test_another_runtime_is_not_seeded(ops, monkeypatch, runtime):
    _register(ops, monkeypatch, runtime=runtime)
    assert ops.get_default_model_raw("fresh") is None
    assert agent_model_seed.new_agent_model("fresh", runtime) is None


def test_a_runtime_left_unset_is_claude_code(ops, monkeypatch):
    _register(ops, monkeypatch, runtime=None)
    assert ops.get_default_model_raw("fresh") == OPUS


# --------------------------------------------------------------------------- #
# The constant
# --------------------------------------------------------------------------- #
def test_the_new_agent_model_is_a_current_catalog_entry_an_admin_could_also_pick():
    entry = next(m for m in model_catalog.MODEL_CATALOG
                 if m.id == agent_model_seed.NEW_AGENT_DEFAULT_MODEL)
    assert agent_model_seed.NEW_AGENT_DEFAULT_MODEL == OPUS
    assert entry.admin_default_selectable
    assert model_catalog.unrunnable_reason(OPUS, "claude-code") is None


def test_the_base_images_claude_code_can_run_it():
    """A new agent is built from the current base image, so the pinned CLI
    must reach the model's minimum, or no new agent would ever be seeded."""
    import re
    from pathlib import Path

    dockerfile = (Path(__file__).resolve().parents[2] / "docker" / "base-image" / "Dockerfile").read_text()
    pinned = re.search(r"^ARG CLAUDE_CODE_VERSION=(\S+)$", dockerfile, re.M).group(1)
    assert model_catalog.claude_code_can_run(OPUS, pinned)


def test_the_platform_default_did_not_move():
    """Option 2 of the issue: the fleet default stays, and the catalog's one
    `recommended` entry stays pinned to it."""
    recommended = [m.id for m in model_catalog.MODEL_CATALOG if m.recommended]
    assert recommended == [PLATFORM] and PLATFORM == "claude-sonnet-5-5"
