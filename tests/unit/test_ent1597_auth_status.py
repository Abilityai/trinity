"""trinity-enterprise#1597 — the managed model source in the auth-mode census.

`subscription_service.derive_auth_mode` is the one auth-mode vocabulary (#471),
shared by the per-agent `AgentAuthStatus` and the fleet pressure batch. An
agent on the managed source reads "managed": it is authenticated, by neither a
subscription nor the platform key. A subscription still wins. With no provider
registered every answer is today's.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import services.model_source_provider as msp
import services.subscription_service as subsvc

pytestmark = pytest.mark.unit


class _Provider:
    def __init__(self, managed=("agent1",)):
        self.managed = set(managed)

    def agent_env(self, agent_name, runtime):
        return None

    def is_managed(self, agent_name):
        return agent_name in self.managed

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        return None

    def on_other_choice(self, agent_name):
        pass


@pytest.fixture(autouse=True)
def _inert():
    msp.clear_provider()
    yield
    msp.clear_provider()


@pytest.mark.parametrize("sub,key,want", [
    (True, True, "subscription"), (True, False, "subscription"),
    (False, True, "api_key"), (False, False, "not_configured"),
])
def test_derive_without_managed_is_todays(sub, key, want):
    assert subsvc.derive_auth_mode(sub, key) == want
    assert subsvc.derive_auth_mode(sub, key, managed=False) == want


@pytest.mark.parametrize("sub,key,want", [
    (True, True, "subscription"), (False, True, "managed"), (False, False, "managed"),
])
def test_derive_managed_sits_between_subscription_and_platform_key(sub, key, want):
    assert subsvc.derive_auth_mode(sub, key, managed=True) == want


def _status(agent, *, subscription=None, platform=False):
    db = MagicMock()
    db.get_agent_subscription.return_value = subscription
    db.get_use_platform_api_key.return_value = platform
    with patch.object(subsvc, "db", db):
        return asyncio.run(subsvc.get_agent_auth_mode(agent))


def test_agent_auth_status_without_provider_is_todays():
    assert _status("agent1").auth_mode == "not_configured"
    assert _status("agent1", platform=True).auth_mode == "api_key"


def test_agent_auth_status_reads_managed():
    msp.register_provider(_Provider())
    assert _status("agent1", platform=True).auth_mode == "managed"
    assert _status("other", platform=True).auth_mode == "api_key"


def test_agent_auth_status_subscription_wins():
    msp.register_provider(_Provider())
    sub = SimpleNamespace(name="team", id="s1")
    assert _status("agent1", subscription=sub).auth_mode == "subscription"


def test_system_agent_never_reads_managed():
    msp.register_provider(_Provider(managed=("trinity-system",)))
    assert _status("trinity-system", platform=True).auth_mode == "api_key"


def test_fleet_batch_reads_managed():
    """The fleet pressure batch uses the same derivation for each row."""
    from routers import agents as agents_router

    async def _pressure(ids):
        return {}

    db = MagicMock()
    db.get_agent_subscription_map.return_value = {
        "agent1": {"subscription_id": None, "subscription_name": None, "use_platform_api_key": True},
        "other": {"subscription_id": None, "subscription_name": None, "use_platform_api_key": True},
    }
    msp.register_provider(_Provider())
    user = MagicMock(role="admin")
    with patch.object(agents_router, "db", db), \
         patch("services.agent_service.helpers.visible_agent_names", return_value=None), \
         patch("services.subscription_headroom_service.pressure_states", _pressure):
        fn = next(r.endpoint for r in agents_router.router.routes
                  if getattr(r, "path", "").endswith("/subscription-pressure"))
        rows = asyncio.run(fn(current_user=user)).agents
    modes = {r.agent_name: r.auth_mode for r in rows}
    assert modes == {"agent1": "managed", "other": "api_key"}
