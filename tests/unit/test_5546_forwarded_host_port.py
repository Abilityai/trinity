"""The URLs Trinity hands out keep the port an install is opened on
(abilityai/trinity#5546).

The production nginx sent the backend `Host $host`, and `$host` has no port. The
backend builds the advertised MCP address, a schedule's webhook URL and its own
redirects from that header, so an install opened at `http://host:8090` handed out
`http://host/mcp`. nginx now adds the port the client named.

Each case starts from the Host a client sends, works out the Host nginx forwards
from the shipped `nginx.conf` and `nginx-server.conf`, and sends that to the real
routes. No nginx runs here: `_nginx_value` evaluates the few directives involved
(`$host`, `$http_host` and a `map`) the way nginx documents them.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = _ROOT / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import dependencies  # noqa: E402
import routers.schedules as schedules_router  # noqa: E402
import routers.settings as settings_router  # noqa: E402
from database import db  # noqa: E402
from models import User  # noqa: E402

pytestmark = pytest.mark.unit

_FRONTEND = _ROOT / "src" / "frontend"


def _directives(name: str) -> str:
    """A config file without its comment lines."""
    lines = (_FRONTEND / name).read_text().splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def _unquoted(token: str) -> str:
    return token[1:-1] if token[:1] == '"' else token


def _nginx_value(expression: str, variables: dict) -> str:
    """Expand nginx variables, looking up the ones a `map` in nginx.conf defines."""
    def lookup(match):
        name = match.group(1)
        return variables[name] if name in variables else _mapped(name, variables)
    return re.sub(r"\$(\w+)", lookup, expression)


def _mapped(name: str, variables: dict) -> str:
    block = re.search(r'^map\s+("[^"]*"|\S+)\s+\$' + name + r"\s*\{\n(.*?)^\}",
                      _directives("nginx.conf"), re.M | re.S)
    assert block, f"nginx.conf defines no ${name}"
    source = _nginx_value(_unquoted(block.group(1)), variables)
    rows = [(_unquoted(key), _unquoted(value)) for key, value in
            re.findall(r'^\s*("[^"]*"|\S+)\s+("[^"]*"|\S+);\s*$', block.group(2), re.M)]
    exact = {key.lower(): value for key, value in rows if key[:1] != "~"}
    if source.lower() in exact:
        return _nginx_value(exact[source.lower()], variables)
    for key, value in rows:
        if key[:1] == "~":
            flags = re.I if key[1:2] == "*" else 0
            pattern = re.sub(r"\\k<(\w+)>", r"(?P=\1)", key.lstrip("~*").replace("(?<", "(?P<"))
            found = re.search(pattern, source, flags)
            if found:
                return _nginx_value(value, {**variables, **found.groupdict()})
    return _nginx_value(exact["default"], variables)


def _forwarded_host(client_host: str) -> str:
    """The Host nginx sends upstream for the Host a client sent."""
    values = set(re.findall(r"^\s*proxy_set_header Host (.+);$", _directives("nginx-server.conf"), re.M))
    assert len(values) == 1, f"the locations forward different hosts: {values}"
    bare = re.sub(r":\d*$", "", client_host).lower()  # what $host holds
    return _nginx_value(values.pop(), {"host": bare, "http_host": client_host})


@pytest.fixture()
def through_nginx(monkeypatch):
    """GET a path the way a client's request reaches the backend."""
    monkeypatch.setattr(db, "get_setting_value", lambda key, default=None: default)
    monkeypatch.delenv("MCP_BIND_ADDRESS", raising=False)
    app = FastAPI()
    app.include_router(settings_router.router)
    app.dependency_overrides[dependencies.get_current_user] = lambda: User(
        id=1, username="admin", role="admin")

    @app.get("/webhook-url")
    def webhook_url(request: Request):
        return schedules_router._build_webhook_url(request, "tok")

    client = TestClient(app, follow_redirects=False)

    def get(path, client_host, proto):
        return client.get(path, headers={"host": _forwarded_host(client_host),
                                         "x-forwarded-proto": proto})
    return get


# What the client sent, the scheme it used, and the origin the URLs must carry.
OPENED_DIRECTLY = [
    ("trinity.test:8090", "http", "http://trinity.test:8090"),
    ("Trinity.Test:8090", "http", "http://trinity.test:8090"),
    ("203.0.113.20:18090", "http", "http://203.0.113.20:18090"),
    ("[2001:db8::7]:8090", "http", "http://[2001:db8::7]:8090"),
]
# The same URLs as before: a proxy on 80 or 443 passes a bare name, and one that
# writes the standard port out does not change what is handed out.
ON_A_STANDARD_PORT = [
    ("trinity.test", "http", "http://trinity.test"),
    ("trinity.test:80", "http", "http://trinity.test"),
    ("trinity.test", "https", "https://trinity.test"),
    ("trinity.test:443", "https", "https://trinity.test"),
    ("trinity.test:443", "http", "http://trinity.test"),
    ("[2001:db8::7]", "https", "https://[2001:db8::7]"),
]
BEHIND_A_PROXY_ON_ANOTHER_PORT = [("trinity.test:8443", "https", "https://trinity.test:8443")]
CASES = OPENED_DIRECTLY + ON_A_STANDARD_PORT + BEHIND_A_PROXY_ON_ANOTHER_PORT


@pytest.mark.parametrize("client_host, proto, origin", CASES)
def test_the_advertised_mcp_address(through_nginx, client_host, proto, origin):
    external = through_nginx("/api/settings/mcp-external-access", client_host, proto)
    assert external.json()["advertised_url"] == f"{origin}/mcp"
    assert through_nginx("/api/settings/mcp-url", client_host, proto).json()["default_url"] == f"{origin}/mcp"


@pytest.mark.parametrize("client_host, proto, origin", CASES)
def test_a_webhook_url(through_nginx, client_host, proto, origin):
    assert through_nginx("/webhook-url", client_host, proto).json() == f"{origin}/api/webhooks/tok"


@pytest.mark.parametrize("client_host, _proto, origin", OPENED_DIRECTLY)
def test_a_redirect_stays_on_the_port(through_nginx, client_host, _proto, origin):
    res = through_nginx("/api/settings/mcp-url/", client_host, "http")
    assert res.status_code == 307
    assert res.headers["location"] == f"{origin}/api/settings/mcp-url"


@pytest.mark.parametrize("http_host", [
    "other.test:8090",        # an absolute request line names trinity.test, the header another host
    "trinity.test:",
    "trinity.test:80a",
    "trinity.test:0",
    "trinity.test:809000",
    "trinity.test:8090/x",
    "trinity.test:8090:9",
    "x.trinity.test:8090",
    "",
])
def test_only_a_plain_port_on_the_same_host_is_added(http_host):
    """nginx refuses most of these itself; the map does not rely on it."""
    assert _mapped("client_port", {"host": "trinity.test", "http_host": http_host}) == ""
