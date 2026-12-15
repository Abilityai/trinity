"""`GET /api/settings/api-keys` says why the mail relay is withheld (trinity-enterprise#1320).

The `resend` block carries `relay_withheld`: the sentence a registered relay
gives for not delivering on this install (no provider of its own), or None.
The platform words nothing itself. On a build with no relay registered (an
open-source build) the field is always None.

The real handler and the real email seam run; only the settings reads and the
admin gate are stubbed.
"""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit

REASON = "The relay is not delivering for this install."


def _live(name: str):
    __import__(name)
    return sys.modules[name]


@pytest.fixture
def world(monkeypatch):
    cr = _live("routers.settings.credentials")
    es = _live("services.email_service")
    cfg = {"provider": "console", "resend_key": ""}
    monkeypatch.setattr(cr, "assert_admin", lambda user, **kw: None)
    monkeypatch.setattr(cr, "get_anthropic_api_key", lambda: "")
    monkeypatch.setattr(cr, "get_github_pat", lambda: "")
    monkeypatch.setattr(cr, "get_gemini_api_key", lambda: "")
    monkeypatch.setattr(cr, "has_secret_setting", lambda key: False)
    monkeypatch.setattr(cr, "settings_service", SimpleNamespace(
        get_resend_api_key=lambda: cfg["resend_key"],
        get_email_provider=lambda: cfg["provider"],
        get_email_from_address=lambda: "noreply@example.com",
        get_gitlab_pat=lambda: "",
    ))
    monkeypatch.setattr(es.email_service, "_runtime_config",
                        lambda: (cfg["provider"], cfg["resend_key"], "noreply@example.com"))
    es.clear_relay()
    yield cr, es, cfg
    es.clear_relay()


def _resend(cr) -> dict:
    admin = MagicMock(username="admin", role="admin", agent_name=None, connector_agent=None, mcp_scope=None)
    return asyncio.run(cr.get_api_keys_status(request=MagicMock(), current_user=admin))["resend"]


def _register(es, withheld):
    async def send(kind, to, fields):
        return False
    es.register_relay(lambda: False, send, withheld=withheld)


def test_the_resend_block_carries_the_relays_reason(world):
    cr, es, _ = world
    _register(es, lambda: REASON)
    assert _resend(cr)["relay_withheld"] == REASON


def test_a_provider_of_its_own_leaves_it_empty(world):
    cr, es, cfg = world
    _register(es, lambda: REASON)
    cfg.update(provider="resend", resend_key="re_key")
    assert _resend(cr)["relay_withheld"] is None


def test_feature_off_no_relay_registered_is_none(world):
    """The other shape: an open-source build registers no relay."""
    cr, _, _ = world
    block = _resend(cr)
    assert "relay_withheld" in block and block["relay_withheld"] is None
    assert block["provider"] == "console"      # the rest of the block is as before


def test_a_non_admin_is_refused_before_the_relay_is_asked(world, monkeypatch):
    """The field rides on an admin-only route: the real gate refuses a non-admin
    with 403, and the relay's reason is never read for them."""
    from fastapi import HTTPException
    cr, es, _ = world
    monkeypatch.setattr(cr, "assert_admin", _live("dependencies").assert_admin)
    asked = []
    monkeypatch.setattr(es.email_service, "relay_withheld", lambda: asked.append(1) or REASON)
    user = MagicMock(username="ada", role="user", agent_name=None, connector_agent=None, mcp_scope=None)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(cr.get_api_keys_status(request=MagicMock(), current_user=user))
    assert refused.value.status_code == 403
    assert asked == []
