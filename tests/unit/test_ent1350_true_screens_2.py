"""trinity-enterprise#1350: what a self-serve instance says, part two.

On an instance with no Claude credential whose agents run on the managed model
source, three screens still said untrue things:

* Workspace chat titles: a managed agent has no Claude credential, so the small
  title call found none and the Settings notice told the owner to add one they
  do not need. A managed agent now keeps the title cut from the first message
  and the health record is not touched.
* First-run setup: the model-source check knew only Claude, OpenRouter and a
  local model, so setup kept asking for a source new agents do not need. It now
  asks the predicate a create asks.
* Cost: OpenCode is given no price for the included models and reports 0 for
  every turn, which the run record stored as a real $0.00. A managed turn's 0
  is now "not reported" (None).
"""
import asyncio
import json
from pathlib import Path

import pytest

from unit.test_ent1383_choose_runtime import _catalog, instance  # noqa: F401 - `instance` is a fixture
import services.model_source_provider as msp

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


class _Source:
    def __init__(self, managed=(), pays=True):
        self.managed, self.pays, self.asked = set(managed), pays, []

    def is_managed(self, agent_name):
        return agent_name in self.managed

    def would_manage(self, agent_name, runtime, request):
        self.asked.append((runtime, getattr(request, "runtime", None)))
        return self.pays


@pytest.fixture(autouse=True)
def _inert():
    msp.clear_provider()
    yield
    msp.clear_provider()


# ---------------------------------------------------------------------------
# 1. Workspace chat titles
# ---------------------------------------------------------------------------

@pytest.fixture()
def titles(monkeypatch):
    from client_portal import service
    monkeypatch.setattr(service, "_title_health", {
        "state": service.TITLE_HEALTH_UNKNOWN, "consecutive_failures": 0,
        "last_ok_at": None, "last_failure_at": None, "last_failure": None,
    })
    monkeypatch.setattr(service, "_resolve_title_auth", lambda agent: None)
    from services import model_gateway
    monkeypatch.setattr(model_gateway, "plan", lambda agent: {"reason": "no platform Anthropic key"})
    return service


def test_a_managed_agent_keeps_its_first_message_title_and_raises_no_notice(titles):
    msp.register_provider(_Source(managed={"atlas"}))
    assert asyncio.run(titles._generate_thread_title("atlas", "Plan the launch", "")) is None
    health = titles.title_generation_health()
    assert health["state"] == titles.TITLE_HEALTH_UNKNOWN
    assert health["consecutive_failures"] == 0 and health["last_failure"] is None


def test_an_agent_with_really_no_credential_still_raises_the_notice(titles):
    msp.register_provider(_Source(managed={"atlas"}))
    assert asyncio.run(titles._generate_thread_title("scribe", "Plan the launch", "")) is None
    health = titles.title_generation_health()
    assert health["state"] == titles.TITLE_HEALTH_NO_CREDENTIAL and "scribe" in health["last_failure"]


def test_with_no_provider_nothing_changes(titles):
    assert asyncio.run(titles._generate_thread_title("atlas", "Plan the launch", "")) is None
    assert titles.title_generation_health()["state"] == titles.TITLE_HEALTH_NO_CREDENTIAL


def test_a_failing_provider_reads_as_not_managed(titles):
    class Broken(_Source):
        def is_managed(self, agent_name):
            raise RuntimeError("unreadable")
    msp.register_provider(Broken())
    assert asyncio.run(titles._generate_thread_title("atlas", "Plan the launch", "")) is None
    assert titles.title_generation_health()["state"] == titles.TITLE_HEALTH_NO_CREDENTIAL


def test_the_thread_still_gets_the_title_cut_from_its_first_message(titles):
    """The fallback is written before any generation; nothing here removes it."""
    assert titles._derive_title("Plan the launch for Friday") == "Plan the launch for Friday"


# ---------------------------------------------------------------------------
# 2. First-run setup: the model source
# ---------------------------------------------------------------------------

def test_first_run_counts_the_included_models_when_new_agents_run_on_them(instance):
    catalog = _catalog()
    catalog.set_default_runtime("opencode")
    source = _Source()
    msp.register_provider(source)
    assert catalog.model_source() == "included"
    # The predicate a plain create asks, for the runtime the default gives it.
    assert source.asked == [("opencode", "opencode")]


@pytest.mark.parametrize("pays", [None, False])
def test_first_run_is_unchanged_when_the_source_would_not_pay(instance, pays):
    catalog = _catalog()
    catalog.set_default_runtime("opencode")
    if pays is not None:
        msp.register_provider(_Source(pays=pays))
    assert catalog.model_source() is None


def test_included_models_do_not_count_while_new_agents_default_to_claude_code(instance):
    catalog = _catalog()
    source = _Source()
    msp.register_provider(source)
    assert catalog.get_default_runtime() == "claude-code"
    assert catalog.model_source() is None
    assert source.asked == []


def test_claude_still_answers_first(instance, monkeypatch):
    catalog = _catalog()
    catalog.set_default_runtime("opencode")
    msp.register_provider(_Source())
    monkeypatch.setattr(catalog, "get_anthropic_api_key", lambda: "sk-ant-not-a-real-key")
    assert catalog.model_source() == "claude"


def test_the_flags_payload_carries_it(instance, monkeypatch):
    from routers.settings import flags
    src = (ROOT / "src/backend/routers/settings/flags.py").read_text()
    assert '"model_source": await asyncio.to_thread(runtime_catalog.model_source)' in src


# ---------------------------------------------------------------------------
# 3. Cost of a managed OpenCode turn
# ---------------------------------------------------------------------------

def _opencode():
    import sys
    base = str(ROOT / "docker/base-image")
    if base not in sys.path:
        sys.path.insert(0, base)
    from agent_server.services import opencode_runtime
    return opencode_runtime


def _turn(cost):
    finish = {"type": "step_finish", "sessionID": "ses_1",
              "part": {"tokens": {"input": 10, "output": 5, "cache": {"read": 0, "write": 119000}}}}
    if cost is not None:
        finish["part"]["cost"] = cost
    return [json.dumps(e) for e in (
        {"type": "step_start", "sessionID": "ses_1", "part": {}},
        {"type": "text", "sessionID": "ses_1", "part": {"text": "done"}},
        finish,
    )]


def test_a_managed_turn_that_reports_zero_is_not_reported():
    _, _, metadata, _, _ = _opencode().parse_opencode_jsonl(_turn(0), unpriced=True)
    assert metadata.cost_usd is None
    assert metadata.input_tokens == 119010  # the tokens are still counted


def test_a_managed_turn_that_reports_a_price_keeps_it():
    _, _, metadata, _, _ = _opencode().parse_opencode_jsonl(_turn(0.0123), unpriced=True)
    assert metadata.cost_usd == pytest.approx(0.0123)


@pytest.mark.parametrize("cost, expected", [(0, 0.0), (0.01, 0.01), (None, None)])
def test_any_other_turn_is_unchanged(cost, expected):
    _, _, metadata, _, _ = _opencode().parse_opencode_jsonl(_turn(cost))
    assert metadata.cost_usd == expected


def test_the_live_turn_marks_a_managed_turn_unpriced():
    """The parse state of a real turn is built with the flag set from the turn's
    own managed source, the same value that picks the provider."""
    src = (ROOT / "docker/base-image/agent_server/services/opencode_runtime.py").read_text()
    assert ("state = _OpenCodeParseState(execution_log=[], metadata=metadata, model=reported,\n"
            "                                     unpriced=source is not None)") in src
