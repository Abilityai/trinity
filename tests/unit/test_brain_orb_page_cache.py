"""The Brain Orb page is revalidated, so its versioned scripts reach returning viewers.

`/brain-orb/index.html` names every script it loads by a `?v=` token, and the
static-asset rule caches those scripts for a year. A viewer who has opened the
page before only asks for a new token if the page itself is checked with the
server, so the page gets its own exact-match location with
`Cache-Control: no-cache`.

nginx drops the server-level `add_header` set in a location that declares its
own, so the shared security-headers include is repeated there. The location
lives in nginx-server.conf, which both listeners in nginx.conf include.
"""
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_FE = _ROOT / "src" / "frontend"
_SERVER = _FE / "nginx-server.conf"
_NGINX = _FE / "nginx.conf"
_PAGE = _FE / "public" / "brain-orb" / "index.html"
_HOST_VIEW = _FE / "src" / "views" / "AgentBrainOrb.vue"
_PAGE_URI = "/brain-orb/index.html"


def _directives(block: str) -> list:
    lines = [ln.split("#", 1)[0].strip() for ln in block.splitlines()]
    return [ln for ln in lines if ln]


def _locations() -> dict:
    """Every `location <modifier?> <pattern> { ... }` in the shared server body."""
    body = _SERVER.read_text()
    found = {}
    for m in re.finditer(r"^\s*location\s+([^{]+?)\s*\{(.*?)^\s*\}", body, re.M | re.S):
        found[" ".join(m.group(1).split())] = _directives(m.group(2))
    return found


def test_the_page_has_an_exact_match_location():
    # An exact match is chosen before the regex rule that caches `.js` and
    # `.css` and before the SPA prefix rule, whatever their order in the file.
    assert f"= {_PAGE_URI}" in _locations()


def test_the_page_is_revalidated_and_never_marked_immutable():
    directives = _locations()[f"= {_PAGE_URI}"]
    cache = [d for d in directives if d.startswith("add_header Cache-Control")]
    assert cache == ['add_header Cache-Control "no-cache";']
    assert not any(d.startswith("expires") for d in directives)


def test_the_page_keeps_the_shared_security_headers():
    directives = _locations()[f"= {_PAGE_URI}"]
    assert "include /etc/nginx/generated/security-headers.conf;" in directives


def test_the_location_is_the_address_the_host_view_frames():
    assert f'src="{_PAGE_URI}"' in _HOST_VIEW.read_text()


def test_the_scripts_the_page_loads_carry_a_version_token():
    # The rule above only helps because each script URL changes with a release.
    # Vendored libraries keep a fixed name; the page's own scripts are the ones
    # that change between releases.
    srcs = re.findall(r'<script[^>]*\ssrc="([^"]+)"', _PAGE.read_text())
    own = [s for s in srcs if not s.startswith(("http:", "https:", "//", "./vendor/"))]
    assert own, "the page loads no script of its own"
    assert [s for s in own if "?v=" not in s] == []


def test_both_listeners_include_the_shared_server_body():
    assert _NGINX.read_text().count("include /etc/nginx/nginx-server.conf;") >= 2 or \
        _NGINX.read_text().count("nginx-server.conf") >= 2
