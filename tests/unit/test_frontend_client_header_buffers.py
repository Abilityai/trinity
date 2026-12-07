"""The frontend nginx accepts the request headers a sign-in proxy produces.

An authenticating reverse proxy in front of Trinity (oauth2-proxy and the like)
keeps its session in cookies, split into chunks of up to 4 KB, and sets one
CSRF cookie per sign-in it starts. Add the cookies other applications set on a
parent domain, and the Cookie header passes nginx's default
`large_client_header_buffers 4 8k`: nginx answers
"400 Request Header Or Cookie Too Large" before any route runs.

Contract:
  - both listeners read request headers with `large_client_header_buffers`
    from a file render-nginx.sh writes, included once in the shared server body;
  - the default is 4 x 32k, enough for a chunked session cookie plus several
    CSRF cookies;
  - `TRINITY_CLIENT_HEADER_BUFFER_SIZE` picks 8k, 16k, 32k or 64k; any other
    value stops the container (the variable's value is never copied into the
    configuration, only one of the four fixed lines is written);
  - the prod and hosted compose files hand the setting to the frontend.
The render script is executed, not read.
"""
import re
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_FE = _ROOT / "src" / "frontend"
_RENDER = _FE / "render-nginx.sh"
_HEADERS = _FE / "security-headers.conf"
_SERVER = _FE / "nginx-server.conf"
_INCLUDE = "include /etc/nginx/generated/client-header-buffers.conf;"


def _render(tmp_path, env=None):
    template = tmp_path / "nginx.conf.template"
    template.write_text("server { set_real_ip_from ${TRINITY_PROXY_GATEWAY}; }\n")
    full_env = {
        "PATH": "/usr/bin:/bin", "TRINITY_PROXY_GATEWAY": "172.30.0.1",
        "TRINITY_NGINX_TEMPLATE": str(template), "TRINITY_NGINX_OUTPUT": str(tmp_path / "default.conf"),
        "TRINITY_HEADERS_SOURCE": str(_HEADERS),
        "TRINITY_HEADERS_OUTPUT": str(tmp_path / "security-headers.conf"),
        **(env or {}),
    }
    return subprocess.run(["sh", str(_RENDER), "true"], env=full_env, capture_output=True,
                          text=True, timeout=20)


def _directives(text: str) -> list:
    lines = [ln.split("#", 1)[0].strip() for ln in text.splitlines()]
    return [ln for ln in lines if ln]


class TestTheRenderedFile:
    def test_default_is_four_32k_buffers(self, tmp_path):
        done = _render(tmp_path)
        assert done.returncode == 0, done.stderr
        out = tmp_path / "client-header-buffers.conf"
        assert _directives(out.read_text()) == ["large_client_header_buffers 4 32k;"]

    @pytest.mark.parametrize("size", ["8k", "16k", "32k", "64k", " 64K "])
    def test_each_allowed_size(self, tmp_path, size):
        done = _render(tmp_path, {"TRINITY_CLIENT_HEADER_BUFFER_SIZE": size})
        assert done.returncode == 0, done.stderr
        want = size.strip().lower()
        out = (tmp_path / "client-header-buffers.conf").read_text()
        assert _directives(out) == [f"large_client_header_buffers 4 {want};"]

    def test_empty_means_the_default(self, tmp_path):
        done = _render(tmp_path, {"TRINITY_CLIENT_HEADER_BUFFER_SIZE": ""})
        assert done.returncode == 0, done.stderr
        out = (tmp_path / "client-header-buffers.conf").read_text()
        assert _directives(out) == ["large_client_header_buffers 4 32k;"]

    @pytest.mark.parametrize("bad", ["1m", "4k", "128k", "32", "32k; add_header X-Injected 1",
                                     "4 32k", "-1k"])
    def test_any_other_value_refuses_to_start(self, tmp_path, bad):
        done = _render(tmp_path, {"TRINITY_CLIENT_HEADER_BUFFER_SIZE": bad})
        assert done.returncode != 0
        assert "TRINITY_CLIENT_HEADER_BUFFER_SIZE" in done.stderr
        assert not (tmp_path / "client-header-buffers.conf").exists()

    def test_written_beside_the_rendered_headers(self, tmp_path):
        """The image's generated directory is the only one the runtime user can write."""
        done = _render(tmp_path, {"TRINITY_CLIENT_HEADER_BUFFERS_OUTPUT": str(tmp_path / "x.conf")})
        assert done.returncode == 0, done.stderr
        assert (tmp_path / "x.conf").exists()
        assert not (tmp_path / "client-header-buffers.conf").exists()


class TestTheServerBody:
    def test_included_once_at_server_level(self):
        """Server level (not http), so a pre-existing http-level conf.d override
        does not make nginx refuse to start with a duplicate directive, and both
        listeners get it through the one shared body."""
        body = _SERVER.read_text()
        assert body.count(_INCLUDE) == 1
        directives = _directives(body)
        first_location = next(i for i, d in enumerate(directives) if d.startswith("location "))
        assert _INCLUDE in directives[:first_location]
        assert not any(d.startswith("large_client_header_buffers") for d in directives)

    def test_both_listeners_include_the_body(self):
        nginx = (_FE / "nginx.conf").read_text()
        assert nginx.count("include /etc/nginx/nginx-server.conf;") == 2


def _service(compose: str, service: str) -> str:
    text = (_ROOT / compose).read_text()
    start = re.search(rf"^  {re.escape(service)}:\n", text, re.M)
    assert start, f"{compose}: no service {service}"
    nxt = re.search(r"^  [a-z][a-z0-9-]*:\n", text[start.end():], re.M)
    return text[start.end(): start.end() + nxt.start()] if nxt else text[start.end():]


@pytest.mark.parametrize("compose", ["docker-compose.prod.yml", "docker-compose.hosted.yml"])
def test_compose_hands_the_setting_to_the_nginx_frontend(compose):
    frontend = _service(compose, "frontend")
    assert "- TRINITY_CLIENT_HEADER_BUFFER_SIZE=${TRINITY_CLIENT_HEADER_BUFFER_SIZE:-32k}" in frontend
