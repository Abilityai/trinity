"""The Workspace roster says whether the viewer's agent is still being set up
(trinity-enterprise#1201).

The roster is the Workspace's only capability channel (#2128). Whether a
person's agent is still being prepared is known only to a module, so the
roster asks the `services.portal_capabilities` seam once per load, keyed on the
caller's own address. With no provider registered (an OSS build) the bit is
False, and a provider that raises is False too (fail closed).

trinity-enterprise#1226 adds a second bit beside it, `agent_setup_stalled`: the
set-up failed and the team has been told. It is asked only while the first bit
is True, so an ordinary Workspace pays nothing for it, and it fails closed the
same way, so the Workspace never says the team was told when it cannot know.
"""
from __future__ import annotations

import pytest
from db_harness import db_backend  # noqa: F401

from unit.test_2128_workspace_rooms_capability import (  # noqa: F401 — fixtures
    _install, _pin_container_state, _seed, entitlements, roster_db,
)

pytestmark = pytest.mark.unit

CAPABILITY = "agent_setup_pending"
STALLED = "agent_setup_stalled"


@pytest.fixture()
def seam():
    from services import portal_capabilities
    portal_capabilities.clear_providers()
    yield portal_capabilities
    portal_capabilities.clear_providers()


@pytest.mark.asyncio
async def test_the_roster_carries_the_providers_answer_for_the_caller(roster_db, entitlements, seam):
    email = _seed(roster_db)
    asked = []

    def provider(e):
        asked.append(e)
        return e == email
    seam.register_provider(CAPABILITY, provider)
    from client_portal import service

    assert (await service.get_roster(email, include_owned=True)).agent_setup_pending is True
    assert (await service.get_roster(email, include_owned=False)).agent_setup_pending is True
    assert (await service.get_roster("other@example.com", include_owned=False)
            ).agent_setup_pending is False
    assert asked == [email, email, "other@example.com"], "asked once per load, for the caller only"


@pytest.mark.asyncio
async def test_an_oss_build_with_no_provider_says_false(roster_db, entitlements, seam):
    email = _seed(roster_db)
    from client_portal import service
    assert (await service.get_roster(email, include_owned=True)).agent_setup_pending is False


@pytest.mark.asyncio
async def test_a_provider_that_raises_says_false(roster_db, entitlements, seam):
    email = _seed(roster_db)

    def boom(e):
        raise RuntimeError("unreadable")
    seam.register_provider(CAPABILITY, boom)
    from client_portal import service
    assert (await service.get_roster(email, include_owned=True)).agent_setup_pending is False


def test_the_model_defaults_false():
    from client_portal.models import PortalRoster
    assert PortalRoster(agents=[]).agent_setup_pending is False


# ---- trinity-enterprise#1226: the stalled bit -----------------------------------


@pytest.mark.asyncio
async def test_stalled_is_asked_only_while_pending(roster_db, entitlements, seam):  # noqa: F811 — the imported fixtures, by name
    email = _seed(roster_db)
    asked = []

    def stalled(e):
        asked.append(e)
        return True
    seam.register_provider(CAPABILITY, lambda e: e == email)
    seam.register_provider(STALLED, stalled)
    from client_portal import service

    roster = await service.get_roster(email, include_owned=False)
    assert roster.agent_setup_pending is True
    assert roster.agent_setup_stalled is True
    other = await service.get_roster("other@example.com", include_owned=False)
    assert other.agent_setup_pending is False
    assert other.agent_setup_stalled is False
    assert asked == [email], "never asked for a viewer who is not pending"


@pytest.mark.asyncio
async def test_a_stalled_provider_that_raises_says_false(roster_db, entitlements, seam):  # noqa: F811 — the imported fixtures, by name
    email = _seed(roster_db)

    def boom(e):
        raise RuntimeError("unreadable")
    seam.register_provider(CAPABILITY, lambda e: True)
    seam.register_provider(STALLED, boom)
    from client_portal import service
    roster = await service.get_roster(email, include_owned=True)
    assert roster.agent_setup_pending is True
    assert roster.agent_setup_stalled is False


@pytest.mark.asyncio
async def test_an_oss_build_says_not_stalled(roster_db, entitlements, seam):  # noqa: F811 — the imported fixtures, by name
    # The feature off: no provider at all. Neither bit is raised, so the
    # Workspace never claims the team was told.
    email = _seed(roster_db)
    from client_portal import service
    roster = await service.get_roster(email, include_owned=True)
    assert roster.agent_setup_pending is False
    assert roster.agent_setup_stalled is False


@pytest.mark.asyncio
async def test_pending_with_no_stalled_provider_says_not_stalled(roster_db, entitlements, seam):  # noqa: F811 — the imported fixtures, by name
    # A module that answers "being set up" but has no stalled answer (an
    # older module, or the feature's other half not yet deployed): the viewer
    # is pending and never told the team was told.
    email = _seed(roster_db)
    seam.register_provider(CAPABILITY, lambda e: e == email)
    from client_portal import service
    for include_owned in (True, False):
        roster = await service.get_roster(email, include_owned=include_owned)
        assert roster.agent_setup_pending is True
        assert roster.agent_setup_stalled is False
        assert roster.model_dump()["agent_setup_stalled"] is False


@pytest.mark.asyncio
async def test_stalled_without_pending_is_never_raised(roster_db, entitlements, seam):  # noqa: F811 — the imported fixtures, by name
    # A stalled answer alone, with nothing saying the viewer is pending, does
    # not reach the payload, and the provider is not asked.
    email = _seed(roster_db)
    asked = []
    seam.register_provider(STALLED, lambda e: asked.append(e) or True)
    from client_portal import service
    assert (await service.get_roster(email, include_owned=True)).agent_setup_stalled is False
    assert asked == []


def test_the_stalled_field_defaults_false():
    from client_portal.models import PortalRoster
    assert PortalRoster(agents=[]).agent_setup_stalled is False
