"""trinity-enterprise#1350 item G: the tools the source denies are denied on
OpenCode, under the names a provider gives for OpenCode.

The denied list is derived twice and stored nowhere: the backend adds it when it
builds a container's guardrails, the agent server turns it into denies when it
builds a turn's config.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_agent`, `_ent1350_harness`

import pytest  # noqa: E402

from _ent1350_harness import Provider, msp  # noqa: E402
from _ent1350_agent import Container, managed_baseline  # noqa: E402

pytestmark = pytest.mark.unit

WEB = ["webfetch", "websearch"]


class Denying(Provider):
    def denied_tools(self, agent_name):
        return list(WEB) if agent_name in self.managed else []


@pytest.fixture
def seam(monkeypatch):
    monkeypatch.setitem(sys.modules, "services.model_source_provider", msp)
    msp.clear_provider()
    msp.register_provider(Denying())
    yield msp
    msp.clear_provider()


@pytest.fixture
def managed(monkeypatch, tmp_path):
    return Container(monkeypatch, tmp_path, managed_baseline())


def _denied(c):
    rules = c.turn_rules()
    assert set(rules.values()) <= {"deny"}
    return set(rules)


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [None, {}, {"disallowed_tools": ["Bash"], "max_turns_task": 9}])
async def test_the_web_tools_are_off_on_a_managed_turn(seam, managed, stored):
    before = None if stored is None else {k: list(v) if isinstance(v, list) else v for k, v in stored.items()}
    built = seam.container_guardrails("scout", "opencode", stored)
    assert stored == before, "the owner's own list is never written"
    managed.guardrails = built
    await managed.run()
    own = {"bash"} if stored and "disallowed_tools" in stored else set()
    # `task` rides along on any deny: a subagent does not inherit the rules.
    assert _denied(managed) == {*WEB, "task", *own}
    assert {managed.turn_file["tools"][name] for name in WEB} == {False}


@pytest.mark.asyncio
async def test_the_claude_names_still_work_and_do_not_double(managed):
    managed.guardrails = {"disallowed_tools": ["WebFetch", "webfetch", "WebSearch", "websearch"]}
    await managed.run()
    assert _denied(managed) == {*WEB, "task"}


@pytest.mark.asyncio
async def test_a_workspace_cannot_turn_them_back_on(managed):
    managed.guardrails = {"disallowed_tools": list(WEB)}
    (managed.home / "opencode.json").write_text(
        '{"permission": {"webfetch": "allow"}, "tools": {"webfetch": true, "websearch": true}}')
    await managed.run()
    assert set(WEB) <= _denied(managed)


def test_an_agent_off_the_source_is_denied_nothing(seam):
    stored = {"disallowed_tools": ["Bash"]}
    assert seam.container_guardrails("somebody-else", "opencode", stored) is stored
