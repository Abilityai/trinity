"""trinity-enterprise#1350 item E: what the backend writes is what the agent
server reads.

The two halves ship in different images and share only names. Here the env the
real create, recreate and rebuild build for a managed OpenCode agent (with a
stand-in provider's values) is the baseline of a real agent-server turn: the
refusal codes arrive, a coded refusal is recognised, and the same agent off the
source carries none of it.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_agent`, `_ent1350_harness`

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from _ent1350_harness import (  # noqa: E402
    REAL_MODULES, Provider, create_env, msp, rebuild_env, recreate_env, settings,
)
from _ent1350_agent import CODES, LEVELS, SOURCE_KEY, Container, error_event  # noqa: E402
from agent_server.services import error_classifier  # noqa: E402

pytestmark = pytest.mark.unit


class FullProvider(Provider):
    """The stand-in, with every value a provider hands an OpenCode agent."""

    def agent_env(self, agent_name, runtime):
        env = super().agent_env(agent_name, runtime)
        return None if env is None else dict(
            env,
            TRINITY_MODEL_SOURCE_API_KEY=SOURCE_KEY,
            TRINITY_MODEL_SOURCE_MODELS=",".join(LEVELS),
            TRINITY_MODEL_SOURCE_SMALL_MODEL=LEVELS[0],
            TRINITY_MODEL_SOURCE_CODES=CODES,
            TRINITY_EXTRA_SECRET_PREFIXES="srckey_",
        )


@pytest.fixture(autouse=True)
def _pinned(monkeypatch):
    for name, module in REAL_MODULES.items():
        monkeypatch.setitem(sys.modules, name, module)
    msp.clear_provider()
    settings(monkeypatch)
    yield
    msp.clear_provider()


def _created(monkeypatch, agent):
    env = create_env(monkeypatch, agent, "opencode")
    return env[0] if isinstance(env, tuple) else env


SITES = {
    "create": _created,
    "recreate": lambda mp, agent: recreate_env(mp, agent, {"AGENT_RUNTIME": "opencode"}),
    "rebuild": lambda mp, agent: rebuild_env(mp, agent, "opencode"),
}


def _baseline(monkeypatch, site, agent):
    env = {k: str(v) for k, v in SITES[site](monkeypatch, agent).items()}
    return dict(env, AGENT_RUNTIME="opencode")


@pytest.mark.parametrize("site", sorted(SITES))
def test_a_managed_containers_codes_reach_the_turn(monkeypatch, tmp_path, site):
    msp.register_provider(FullProvider())
    c = Container(monkeypatch, tmp_path, _baseline(monkeypatch, site, "scout"))
    assert error_classifier.model_source_codes() == frozenset(CODES.split(","))
    assert asyncio.run(c.run("level-c"))[0] == "ok"
    assert c.top["enabled_providers"] == ["managed"]
    c.out = {"stdout": [error_event("Not on your plan. [level_not_on_plan]", 403)], "stderr": "", "rc": 1}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(c.run())
    assert exc.value.detail["source_code"] == "level_not_on_plan"


@pytest.mark.parametrize("site", sorted(SITES))
def test_an_agent_off_the_source_carries_no_source_name(monkeypatch, site):
    msp.register_provider(FullProvider(managed=("somebody-else",)))
    assert not [k for k in _baseline(monkeypatch, site, "scout")
                if k.startswith(("TRINITY_MODEL_SOURCE", "TRINITY_EXTRA_SECRET"))]


def test_the_image_declares_the_capability_beside_its_agent_server():
    """The backend reads this label before it puts an agent on the source."""
    text = (Path(__file__).resolve().parents[2] / "docker" / "base-image" / "Dockerfile").read_text()
    copied = text.index("./agent_server /app/agent_server")
    assert text.count('\nLABEL trinity.opencode-model-source="1"\n') == 1
    assert text.index('LABEL trinity.opencode-model-source="1"') > copied, "in the layer that ships the code"
