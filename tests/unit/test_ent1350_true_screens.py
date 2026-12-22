"""trinity-enterprise#1350: what the screens say about OpenCode is what a create does.

When a registered model source would pay for a plain OpenCode create, the
create succeeds with no key on the instance. The runtime catalog said
otherwise ("the agent is not created until then"). It now asks the predicate
the create itself asks. With no provider, or one that would not pay, every
answer is unchanged.
"""
import asyncio
import json

import pytest
from fastapi import HTTPException

from unit.test_ent1383_choose_runtime import (  # noqa: F401 - `instance` is a fixture
    OPENROUTER_KEY,
    _catalog,
    _checked,
    _config,
    _row,
    _user,
    instance,
)
import services.model_source_provider as msp

pytestmark = pytest.mark.unit

INCLUDED = "It runs on the models included with this instance."


class _Source:
    def __init__(self, pays=True, fail=False):
        self.pays, self.fail, self.asked = pays, fail, []

    def is_managed(self, agent_name):
        return False

    def would_manage(self, agent_name, runtime, request):
        self.asked.append((runtime, request))
        if self.fail:
            raise RuntimeError("unreadable")
        return self.pays


@pytest.fixture(autouse=True)
def _inert():
    msp.clear_provider()
    yield
    msp.clear_provider()


def _created(instance):
    try:
        _checked(_config(runtime="opencode"))
        return True
    except HTTPException:
        return False


def test_opencode_is_available_when_the_source_would_pay(instance):
    msp.register_provider(_Source())
    row = _row("opencode")
    assert row["available"] is True
    assert row["reason"] is None and row["fix"] is None
    assert row["needs"] == f"Nothing to add. {INCLUDED}"
    # The instance's OpenCode default model is not what such an agent runs.
    assert row["model"] is None


@pytest.mark.parametrize("source", [None, _Source(pays=False), _Source(fail=True)])
def test_the_list_is_unchanged_when_the_source_would_not_pay(instance, source):
    before = json.dumps(_catalog().list_runtimes())
    if source:
        msp.register_provider(source)
    assert json.dumps(_catalog().list_runtimes()) == before
    assert _row("opencode")["available"] is False


@pytest.mark.parametrize("pays", [None, True, False])
@pytest.mark.parametrize("key", ["", OPENROUTER_KEY])
def test_the_list_agrees_with_the_create(instance, pays, key):
    instance.rows["platform_default_model_opencode"] = "openrouter/vendor/model-x"
    instance.keys["openrouter"] = key
    if pays is not None:
        msp.register_provider(_Source(pays=pays))
    assert _row("opencode")["available"] is _created(instance) is bool(pays or key)


def test_the_source_is_asked_once_about_a_plain_opencode_create(instance):
    source = _Source()
    msp.register_provider(source)
    _catalog().list_runtimes()
    assert len(source.asked) == 1
    runtime, request = source.asked[0]
    assert runtime == "opencode"
    plain = _config(runtime="opencode").model_dump(exclude={"name"})
    assert request.model_dump(exclude={"name"}) == plain


def test_the_other_runtimes_do_not_change(instance):
    before = [r for r in _catalog().list_runtimes() if r["id"] != "opencode"]
    msp.register_provider(_Source())
    assert [r for r in _catalog().list_runtimes() if r["id"] != "opencode"] == before


def test_every_surface_reads_the_same_answer(instance):
    """The create dialog and the MCP tool, the Settings default, and the
    Settings provider panel."""
    from routers import agents as agents_router
    from routers.settings import agent_defaults, provider_keys

    msp.register_provider(_Source())
    listed = asyncio.run(agents_router.list_agent_runtimes(current_user=_user()))
    default = asyncio.run(agent_defaults.get_default_agent_runtime(current_user=_user()))
    assert listed["runtimes"] == default["runtimes"] == _catalog().list_runtimes()

    panel = asyncio.run(provider_keys.get_opencode_provider_settings(current_user=_user()))
    assert (panel["ready"], panel["reason"], panel["fix"]) == (True, None, None)
    # It must not claim the instance has what an unusable model's provider needs.
    assert panel["effective_model"] is None


def test_the_provider_panel_is_unchanged_without_a_source(instance):
    from routers.settings import provider_keys

    panel = asyncio.run(provider_keys.get_opencode_provider_settings(current_user=_user()))
    assert panel["ready"] is False
    assert panel["effective_model"] == "anthropic/claude-sonnet-5"
