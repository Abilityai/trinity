"""The backend's own redirects carry the scheme the visitor used
(abilityai/trinity#5546).

For a path that differs only by a trailing slash the router answers 307 with an
absolute `Location`, built from the scheme of the connection it received. Behind
a proxy that terminates HTTPS that connection is plain http, so the visitor was
sent to `http://`. These tests ask the real application, middleware included.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

pytestmark = pytest.mark.unit

ASKED = "/api/settings/mcp-url/"
SERVED = "/api/settings/mcp-url"


def _ask(path=ASKED, host="trinity.test", proto=None):
    """GET through main.app; returns (status, Location)."""
    import main
    from starlette.testclient import TestClient

    headers = {"host": host}
    if proto is not None:
        headers["x-forwarded-proto"] = proto
    # Not a context manager: the application's startup does not run.
    res = TestClient(main.app, follow_redirects=False).get(path, headers=headers)
    return res.status_code, res.headers.get("location")


@pytest.mark.parametrize("proto", ["https", "HTTPS", " https ", "https, http"])
def test_behind_https_the_redirect_is_https(proto):
    assert _ask(proto=proto) == (307, f"https://trinity.test{SERVED}")


@pytest.mark.parametrize("host", ["trinity.test:8443", "[2001:db8::7]", "[2001:db8::7]:8443"])
def test_the_host_and_port_are_kept(host):
    assert _ask(host=host, proto="https") == (307, f"https://{host}{SERVED}")


def test_the_query_is_kept_even_when_it_holds_an_address():
    path = f"{ASKED}?next=http://trinity.test/x"
    assert _ask(path, proto="https") == (307, f"https://trinity.test{SERVED}?next=http://trinity.test/x")


@pytest.mark.parametrize("proto", [None, "http", "http, https", "", "httpsx", "wss"])
def test_without_https_the_redirect_is_as_before(proto):
    assert _ask(proto=proto) == (307, f"http://trinity.test{SERVED}")


def test_a_redirect_a_route_chose_is_left_alone(monkeypatch):
    """The Slack callback goes to the address the operator configured, even when
    that is this very host."""
    import routers.slack as slack

    configured = "http://trinity.test/settings?slack=error"
    monkeypatch.setattr(slack.slack_service, "get_oauth_callback_redirect", lambda *a, **k: configured)
    path = "/api/public/slack/oauth/callback?error=access_denied"
    assert _ask(path, proto="https") == (307, configured)


@pytest.mark.parametrize("scope", [
    {"type": "lifespan"},
    {"type": "websocket", "headers": [(b"host", b"trinity.test"), (b"x-forwarded-proto", b"https")]},
    {"type": "http", "headers": [(b"host", b"trinity.test")]},
    {"type": "http", "headers": [(b"host", b"trinity.test"), (b"x-forwarded-proto", b"http")]},
    {"type": "http", "headers": [(b"x-forwarded-proto", b"https")]},
])
def test_any_other_request_passes_through_untouched(scope):
    from utils.public_url import SlashRedirectScheme

    seen = []

    async def app(*args):
        seen.append(args)

    receive, send = object(), object()
    asyncio.run(SlashRedirectScheme(app)(scope, receive, send))
    assert [tuple(map(id, args)) for args in seen] == [(id(scope), id(receive), id(send))]
