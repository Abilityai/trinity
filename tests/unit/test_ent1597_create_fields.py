"""A create request can name a managed model source and a level for it
(trinity-enterprise#1597). The two fields are generic: the public backend only
carries them to the registered provider's ``prepare_create``; with no provider
they change nothing."""
from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from models import AgentConfig
from services import model_source_provider


@pytest.fixture(autouse=True)
def _clear():
    model_source_provider.clear_provider()
    yield
    model_source_provider.clear_provider()


def test_the_fields_default_to_unset():
    config = AgentConfig(name="analytics")
    assert config.model_source is None and config.model_tier is None


def test_the_provider_reads_both_fields_from_the_create_request():
    seen = {}

    class _Provider:
        def agent_env(self, *a):
            return None

        def is_managed(self, name):
            return False

        def resolve_model(self, *a, **k):
            return None

        def on_other_choice(self, name):
            pass

        async def prepare_create(self, agent_name, runtime, request):
            seen.update(source=request.model_source, tier=request.model_tier)
            return True

    model_source_provider.register_provider(_Provider())
    config = AgentConfig(name="analytics", model_source="managed", model_tier="standard")
    assert asyncio.run(model_source_provider.prepare_create("analytics", "claude-code", config)) is True
    assert seen == {"source": "managed", "tier": "standard"}


@pytest.mark.parametrize("field", ["model_source", "model_tier"])
def test_an_overlong_value_is_refused(field):
    with pytest.raises(ValidationError):
        AgentConfig(name="analytics", **{field: "x" * 65})


def test_with_no_provider_the_fields_change_nothing():
    config = AgentConfig(name="analytics", model_source="managed", model_tier="standard")
    assert asyncio.run(model_source_provider.prepare_create("analytics", "claude-code", config)) is False
