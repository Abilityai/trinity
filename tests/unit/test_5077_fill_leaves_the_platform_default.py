"""An agent whose owner chose no model keeps following the platform default (#5077).

The boot fill used to end with the running agent's own ``GET /api/model``. That
value is the model of its last chat turn, so the platform default of the day
became the agent's own model at the next backend boot, and a later default no
longer reached it.

Each case walks the sequence of the report: turns, a backend restart (the fill),
a changed platform default, and the model the agent's next turn resolves to. The
column is a real database, and the fill and the resolver run with their own
readers; only Docker and the agent's HTTP server are doubles. The server double
keeps its model the way the agent image does (``claude_code.execute``): a turn
that names none runs on what is in memory, else on the image's built-in default,
and the model a turn ran on stays in memory.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

pytestmark = pytest.mark.unit

OLD_DEFAULT = "claude-sonnet-4-6"
NEW_DEFAULT = "claude-sonnet-5-5"
LATER_DEFAULT = "claude-opus-5"        # what an admin, or a later release, moves to
PICKED = "claude-fable-5-1"            # never a built-in default
OLD_CLI, NEW_CLI = None, "2.1.355"     # an image from before the label, and a current one


class Agent:
    """One agent container: its image, its env, its files, its memory."""

    def __init__(self, *, built_in, cli, env_model=None, template=None):
        self.env_model, self.template = env_model, template
        self.status = "running"
        self.start_on(built_in, cli)

    def start_on(self, built_in, cli):
        """A (re)start on an image: a new process, so memory is the env again."""
        self.built_in, self.cli, self.memory = built_in, cli, self.env_model

    def chat(self, model=None):
        self.memory = model or self.memory or self.built_in
        return self.memory


class Install:
    def __init__(self, ops):
        self.ops, self.agents, self.asked = ops, {}, []
        self.default, self.saved = OLD_DEFAULT, False

    def add(self, name, **kw):
        from sqlalchemy import insert
        from db.engine import get_engine
        from db.tables import agent_ownership
        with get_engine().begin() as conn:
            conn.execute(insert(agent_ownership).values(
                agent_name=name, owner_id=1, created_at="2026-11-12T00:00:00Z"))
        self.agents[name] = Agent(**kw)
        return self.agents[name]

    def boot(self):
        """A backend boot: the fill, as the boot task calls it."""
        from services.agent_model_seed import fill_blank_default_models
        return asyncio.run(fill_blank_default_models(db_ops=self.ops))

    def next_turn(self, name):
        from services.agent_model_service import resolve_default_model
        resolved = resolve_default_model(
            name, runtime="claude-code", db_ops=self.ops, settings=self,
            cli_version=lambda n: self.agents[n].cli)
        return resolved.model, resolved.source

    # the two settings reads the resolver makes
    def get_platform_default_model(self, runtime=None):
        return self.default

    def platform_default_model_is_saved(self):
        return self.saved


class _Server:
    def __init__(self, install, name):
        self.install, self.name = install, name

    async def get(self, path, timeout=None):
        self.install.asked.append((self.name, path))
        agent = self.install.agents[self.name]
        if path == "/api/model":
            return httpx.Response(200, json={"model": agent.memory})
        if path.startswith("/api/files/download") and agent.template is not None:
            return httpx.Response(200, text=agent.template)
        return httpx.Response(404, json={"detail": "not found"})


@pytest.fixture()
def install(tmp_path, monkeypatch):
    db_file = tmp_path / "trinity-5077.db"
    monkeypatch.setenv("TRINITY_DB_PATH", str(db_file))
    import db.connection as conn_mod
    monkeypatch.setattr(conn_mod, "DB_PATH", str(db_file))
    from db.agents import AgentOperations
    from db.engine import get_engine
    from db.tables import agent_ownership, metadata
    metadata.create_all(get_engine(), tables=[agent_ownership])
    inst = Install(AgentOperations.__new__(AgentOperations))

    import services.agent_client as agent_client
    import services.docker_service as docker_service
    monkeypatch.setattr(agent_client, "get_agent_client", lambda name: _Server(inst, name))
    monkeypatch.setattr(docker_service, "list_all_agents_fast", lambda: [
        SimpleNamespace(name=n, runtime="claude-code", status=a.status)
        for n, a in inst.agents.items()])
    monkeypatch.setattr(docker_service, "read_runtime_model",
                        lambda name, **kw: inst.agents[name].env_model)
    return inst


def _upgrade(install):
    install.default = NEW_DEFAULT


# --------------------------------------------------------------------------- #
# The four cases of the report
# --------------------------------------------------------------------------- #
def test_a_turn_on_the_old_release_then_a_restart_does_not_pin_the_old_default(install):
    agent = install.add("ran-turns", built_in=OLD_DEFAULT, cli=OLD_CLI)
    assert agent.chat() == OLD_DEFAULT
    install.boot()
    _upgrade(install)
    agent.start_on(NEW_DEFAULT, NEW_CLI)
    assert install.next_turn("ran-turns") == (NEW_DEFAULT, "platform_default")


def test_an_agent_that_never_ran_a_turn_follows_the_new_default(install):
    agent = install.add("idle", built_in=OLD_DEFAULT, cli=OLD_CLI)
    install.boot()
    _upgrade(install)
    agent.start_on(NEW_DEFAULT, NEW_CLI)
    assert install.next_turn("idle") == (NEW_DEFAULT, "platform_default")


def test_the_step_down_model_is_not_kept_once_the_agent_is_on_the_new_image(install):
    agent = install.add("old-image", built_in=OLD_DEFAULT, cli=OLD_CLI)
    _upgrade(install)
    stepped_down, source = install.next_turn("old-image")
    assert (stepped_down, source) == (OLD_DEFAULT, "platform_default")
    agent.chat(stepped_down)
    install.boot()
    agent.start_on(NEW_DEFAULT, NEW_CLI)
    assert install.next_turn("old-image") == (NEW_DEFAULT, "platform_default")


@pytest.mark.parametrize("saved", [True, False], ids=["an-admin-saves-one", "a-release-moves-it"])
def test_a_turn_on_the_current_default_still_follows_the_next_one(install, saved):
    _upgrade(install)
    agent = install.add("new-image", built_in=NEW_DEFAULT, cli=NEW_CLI)
    assert agent.chat() == NEW_DEFAULT
    install.boot()
    assert install.next_turn("new-image") == (NEW_DEFAULT, "platform_default")
    install.default, install.saved = LATER_DEFAULT, saved
    assert install.next_turn("new-image") == (LATER_DEFAULT, "platform_default")


# --------------------------------------------------------------------------- #
# What one turn named is not the agent's own model either
# --------------------------------------------------------------------------- #
def test_a_model_named_for_one_turn_is_not_stored(install):
    agent = install.add("one-turn", built_in=OLD_DEFAULT, cli=NEW_CLI)
    agent.chat(PICKED)
    counts = install.boot()
    assert install.ops.get_default_model_raw("one-turn") is None
    assert counts["nothing_declared"] == 1 and counts["filled"] == 0
    assert ("one-turn", "/api/model") not in install.asked


# --------------------------------------------------------------------------- #
# What somebody did choose stays, through boots and a changed default
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("choice", ["settings", "env", "template"])
@pytest.mark.parametrize("model", [PICKED, OLD_DEFAULT],
                         ids=["another-model", "the-default-of-the-day"])
def test_a_chosen_model_is_kept(install, choice, model):
    agent = install.add(
        "chosen", built_in=OLD_DEFAULT, cli=OLD_CLI,
        env_model=model if choice == "env" else None,
        template=f"name: scout\nruntime:\n  model: {model}\n" if choice == "template" else None)
    if choice == "settings":
        assert install.ops.set_default_model("chosen", model)
    agent.chat("claude-haiku-4-5-20251001")      # a turn on something else
    install.boot()
    _upgrade(install)
    agent.start_on(NEW_DEFAULT, NEW_CLI)
    install.boot()
    assert install.next_turn("chosen") == (model, "agent")


def test_a_fresh_install_with_no_agents_fills_nothing(install):
    assert install.boot() == {"blank": 0, "filled": 0, "nothing_declared": 0,
                              "refused": 0, "failed": 0}
