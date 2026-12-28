"""A connector that is off is off for its key too
(abilityai/trinity-enterprise#1753). The playbook list and the receipt refused a
key while the connector was off; a chat with the same key still ran. The panel
now has one switch and says that nobody can use the agent while it is off."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ent1681_connector_chat_answer import (  # noqa: E402, F401
    CONNECTOR, PERSONAL_KEY, SESSION, _body, _chat, world)

pytestmark = pytest.mark.unit


@pytest.fixture
def switch(monkeypatch):
    from services import connector_service
    row = {"value": None}
    monkeypatch.setattr(connector_service.db, "get_connector_config", lambda _agent: row["value"])
    return row


def test_a_key_starts_nothing_while_the_connector_is_off(world, switch):  # noqa: F811
    switch["value"] = {"enabled": False, "exposed_playbooks": None}
    with pytest.raises(HTTPException) as refused:
        _chat(world, CONNECTOR)
    assert refused.value.status_code == 403
    assert refused.value.detail == "Connector is disabled for this agent"
    assert (world.seen["admitted"], world.seen["ran"]) == (0, 0)


@pytest.mark.parametrize("row", [{"enabled": True, "exposed_playbooks": None}, None], ids=["on", "no-row"])
def test_a_key_runs_while_it_is_on(world, switch, row):  # noqa: F811
    switch["value"] = row
    assert _body(_chat(world, CONNECTOR))["response"] == "the reply"


@pytest.mark.parametrize("principal", [SESSION, PERSONAL_KEY], ids=["session", "own-key"])
def test_the_switch_is_the_connectors_alone(world, switch, principal):  # noqa: F811
    switch["value"] = {"enabled": False, "exposed_playbooks": None}
    _chat(world, principal)
    assert world.seen["ran"] == 1
