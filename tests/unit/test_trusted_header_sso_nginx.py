"""Trusted-header SSO, the nginx half: the bundled nginx forwards the
authenticating proxy's identity headers to the backend only from that proxy's
address, and strips them from every other caller.

The backend half (`test_trusted_header_sso.py`) believes the header only from
nginx's address. Without this half, any caller that reached nginx around the
proxy could supply the header and nginx would relay it from a trusted peer.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_FRONTEND = _ROOT / "src" / "frontend"
_RENDER = _FRONTEND / "render-nginx.sh"
_HEADERS = _FRONTEND / "security-headers.conf"
_SSO_HEADERS = ("X-Forwarded-Email", "X-Forwarded-User", "X-Forwarded-Preferred-Username")


def _render(tmp_path, **env):
    template = tmp_path / "nginx.conf.template"
    template.write_text("server { set_real_ip_from ${TRINITY_PROXY_GATEWAY}; }\n")
    full_env = {
        "PATH": "/usr/bin:/bin", "TRINITY_PROXY_GATEWAY": "172.30.0.1",
        "TRINITY_NGINX_TEMPLATE": str(template), "TRINITY_NGINX_OUTPUT": str(tmp_path / "default.conf"),
        "TRINITY_HEADERS_SOURCE": str(_HEADERS), "TRINITY_HEADERS_OUTPUT": str(tmp_path / "headers.conf"),
        **env,
    }
    return subprocess.run(["sh", str(_RENDER), "true"], env=full_env, capture_output=True,
                          text=True, timeout=20)


def test_unset_proxy_address_forwards_no_identity_header(tmp_path):
    done = _render(tmp_path)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "sso-proxy.conf").read_text() == ""


def test_proxy_address_becomes_the_one_geo_entry(tmp_path):
    done = _render(tmp_path, TRINITY_SSO_PROXY_ADDR="172.30.0.10")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "sso-proxy.conf").read_text() == "172.30.0.10 1;\n"


@pytest.mark.parametrize("value", [
    "172.30.0.1",                       # the bridge gateway: every published-port caller
    "0.0.0.0/0", "172.30.0.0/24",       # ranges are not one proxy
    "172.30.0.10; default 1",           # configuration injection
    "proxy", "172.30.0.256", "::1",
])
def test_unsafe_proxy_address_stops_the_container(tmp_path, value):
    done = _render(tmp_path, TRINITY_SSO_PROXY_ADDR=value)
    assert done.returncode != 0
    assert not (tmp_path / "sso-proxy.conf").exists()


def test_geo_keys_on_the_tcp_peer_and_defaults_to_strip():
    conf = (_FRONTEND / "nginx.conf").read_text()
    geo = re.search(r"geo\s+(\S+)\s+\$sso_proxy_peer\s*\{(.*?)\}", conf, re.S)
    assert geo, "nginx.conf has no $sso_proxy_peer geo block"
    # $realip_remote_addr is the socket peer on BOTH listeners; $remote_addr on
    # the PROXY-protocol listener is whatever the PROXY header claimed.
    assert geo.group(1) == "$realip_remote_addr"
    assert re.search(r"default\s+0;", geo.group(2))
    assert "include /etc/nginx/generated/sso-proxy.conf;" in geo.group(2)
    for var, header in (("email", "email"), ("user", "user"),
                        ("preferred_username", "preferred_username")):
        m = re.search(rf"map \$sso_proxy_peer \$sso_forwarded_{var} \{{(.*?)\}}", conf, re.S)
        assert m, var
        assert re.search(r'default\s+"";', m.group(1))
        assert re.search(rf"1\s+\$http_x_forwarded_{header};", m.group(1))


def test_every_backend_location_gates_the_identity_headers():
    body = (_FRONTEND / "nginx-server.conf").read_text()
    locations = re.findall(r"^    (location [^{\n]+\{.*?\n    \})", body, re.S | re.M)
    backend = [loc for loc in locations if "proxy_pass http://trinity-backend" in loc]
    assert len(backend) >= 4, "expected /api/, /.well-known/aauth-, /a2a/ and /ws"
    for loc in backend:
        head = loc.splitlines()[0]
        for name in _SSO_HEADERS:
            var = "$sso_forwarded_" + name.split("X-Forwarded-")[1].lower().replace("-", "_")
            assert f"proxy_set_header {name} {var};" in loc, f"{head}: {name} not gated"
    api = next(loc for loc in backend if loc.startswith("location /api/"))
    assert "X-Forwarded-Email $sso_forwarded_email" in api


@pytest.mark.parametrize("name", ["docker-compose.prod.yml", "docker-compose.hosted.yml"])
def test_compose_wires_the_knobs_off_by_default(name):
    text = (_ROOT / name).read_text()
    assert "TRUSTED_HEADER_AUTH_ENABLED=${TRUSTED_HEADER_AUTH_ENABLED:-false}" in text
    assert "TRUSTED_HEADER_AUTH_HEADER=${TRUSTED_HEADER_AUTH_HEADER:-X-Forwarded-Email}" in text
    assert "TRUSTED_HEADER_AUTH_PROXY_CIDRS=${TRUSTED_HEADER_AUTH_PROXY_CIDRS:-}" in text
    assert "TRINITY_SSO_PROXY_ADDR=${TRINITY_SSO_PROXY_ADDR:-}" in text


def test_env_example_documents_the_knobs_off():
    example = (_ROOT / ".env.example").read_text()
    assert re.search(r"^TRUSTED_HEADER_AUTH_ENABLED=false$", example, re.M)
    assert re.search(r"^TRUSTED_HEADER_AUTH_PROXY_CIDRS=$", example, re.M)
    assert re.search(r"^TRUSTED_HEADER_AUTH_HEADER=X-Forwarded-Email$", example, re.M)
    assert re.search(r"^TRINITY_SSO_PROXY_ADDR=$", example, re.M)
