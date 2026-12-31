"""The pages of the MCP sign-in keep their own headers (abilityai/trinity-enterprise#1752).

A person comes to them from an app's window and leaves with a one-time code in
the address, so the page sends ``Referrer-Policy: no-referrer`` and leaves the
opener alone. Two places add headers after the page: the backend middleware and
nginx. The middleware runs here for real, cut out of ``main.py``. The nginx file
is read: its consumer is nginx.
"""
import ast
import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]


def _through_the_middleware(**set_by_route):
    from starlette.responses import Response
    tree = ast.parse((_ROOT / "src/backend/main.py").read_text())
    (function,) = [n for n in tree.body if getattr(n, "name", "") == "add_security_headers"]
    assert [ast.unparse(d) for d in function.decorator_list] == ["app.middleware('http')"]
    function.decorator_list = []
    scope = {"Request": object}
    exec(compile(ast.Module([function], []), "main.py", "exec"), scope)  # noqa: S102

    async def route(_request):
        return Response("", headers={k.replace("_", "-"): v for k, v in set_by_route.items()})
    request = SimpleNamespace(url=SimpleNamespace(scheme="https"), headers={})
    return asyncio.run(scope["add_security_headers"](request, route)).headers


def test_a_page_keeps_the_two_headers_it_sets():
    headers = _through_the_middleware(referrer_policy="no-referrer", cross_origin_opener_policy="unsafe-none")
    assert headers.getlist("referrer-policy") == ["no-referrer"]
    assert headers.getlist("cross-origin-opener-policy") == ["unsafe-none"]


def test_every_other_answer_keeps_the_strict_ones():
    headers = _through_the_middleware(x_frame_options="ALLOWALL")
    assert headers.getlist("referrer-policy") == ["strict-origin-when-cross-origin"]
    assert headers.getlist("cross-origin-opener-policy") == ["same-origin"]
    assert headers.getlist("x-frame-options") == ["DENY"], "framing is not a page's choice"


@pytest.mark.parametrize("prefix", ["/oauth/", "/.well-known/oauth-"])
def test_nginx_hands_the_sign_in_to_the_backend_with_no_header_of_its_own(prefix):
    """nginx drops the headers of the server block in a location that has one of
    its own; with them the page would carry two policies of each kind."""
    conf = (_ROOT / "src/frontend/nginx-server.conf").read_text()
    block = re.search(r"^    location \^~ " + re.escape(prefix) + r" \{\n(.*?)^    \}", conf, re.M | re.S)
    assert block, f"no location for {prefix}"
    lines = [line.strip() for line in block.group(1).splitlines() if line.strip()]
    assert "proxy_pass http://trinity-backend:8000;" in lines
    assert "proxy_set_header Host $host$client_port;" in lines, "the backend offers sign-in by host"
    assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in lines
    assert "proxy_set_header X-Forwarded-Proto $fwd_proto;" in lines
    assert [line for line in lines if line.startswith(("add_header", "include"))] == [
        'add_header X-Robots-Tag "noindex" always;']
