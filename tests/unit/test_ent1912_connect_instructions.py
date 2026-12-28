"""Connect my computer: the instructions route, the pasted line and the
scope guard (ent#1912, CP3).

The app is built from ``routers.mcp_connect`` alone (never ``import main``).
"""

from __future__ import annotations

import importlib
import ast
import inspect
import sys
import textwrap

import module_split_guard
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services import mcp_connect_service as svc

pytestmark = pytest.mark.unit

_AUDIT = "services.platform_audit_service"
route = None  # bound by ``_router`` below, with the real audit service in force


@pytest.fixture(autouse=True)
def _router(monkeypatch):
    """Import the router while the real audit service is the one in sys.modules.

    A neighbour file collected earlier in the same process may have left a
    file-less stand-in for the audit service in sys.modules (CI shuffles file
    order); the router binds it at import, so make sure it binds the real one.
    The eviction goes through the guard, so teardown puts the neighbour's
    stand-in back.
    """
    global route
    if "routers.mcp_connect" not in sys.modules:
        stand_in = sys.modules.get(_AUDIT)
        if stand_in is not None and not getattr(stand_in, "__file__", None):
            module_split_guard.evict(monkeypatch, _AUDIT)
    route = importlib.import_module("routers.mcp_connect")
    return route


INSTRUCTIONS = "/api/mcp/connect/instructions"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    app = FastAPI()
    app.include_router(route.router)
    return TestClient(app)


class TestInstructionsRoute:
    def test_public_markdown_with_the_instance_url(self, client):
        resp = client.get(INSTRUCTIONS)
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/markdown")
        text = resp.text
        assert "{{INSTANCE_URL}}" not in text
        assert resp.headers["cache-control"] == "no-store"

    def test_unconfigured_address_is_a_placeholder_not_the_host(self, client):
        resp = client.get(INSTRUCTIONS, headers={"Host": "evil.example.net"})
        text = resp.text
        assert "evil.example.net" not in text
        assert "testserver" not in text
        assert f"POST {route.INSTANCE_URL_UNSET}/api/mcp/connect" in text
        assert f'INSTANCE = "{route.INSTANCE_URL_UNSET}"' in text
        assert resp.headers["cache-control"] == "no-store"

    def test_configured_address_wins_over_a_foreign_host(self, client, monkeypatch):
        monkeypatch.setenv("FRONTEND_URL", "https://trinity.example.com/")
        resp = client.get(
            INSTRUCTIONS,
            headers={"Host": "evil.example.net", "X-Forwarded-Host": "evil2.example.net"},
        )
        text = resp.text
        assert "POST https://trinity.example.com/api/mcp/connect" in text
        assert 'INSTANCE = "https://trinity.example.com"' in text
        assert "evil" not in text
        assert resp.headers["cache-control"] == "no-store"

    def test_same_configured_address_as_the_issue_route(self, monkeypatch):
        monkeypatch.setenv("FRONTEND_URL", "https://trinity.example.com/")
        assert route._configured_instance_url() == "https://trinity.example.com"
        assert route._instance_url(None) == "https://trinity.example.com"

    def test_every_contract_step_is_present(self, client):
        text = client.get(INSTRUCTIONS).text
        assert "/api/mcp/connect" in text                       # the exchange URL
        assert "0600" in text and "0o600" in text               # the file mode, said and done
        assert "print only `connected`" in text                 # print only connected
        assert "Never show the key" in text                     # never show the key
        assert "Never put it on a command line" in text
        assert "Authorization: Bearer" in text                  # the generic harness section
        assert "/trinity:connect" in text                       # the optional shortcut
        assert "Settings → MCP Keys" in text                    # how to revoke

    def test_the_script_prints_nothing_but_the_outcome(self, client):
        text = client.get(INSTRUCTIONS).text
        script = text.split("python3 - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        tree = ast.parse(script)
        printed = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "print"
        ]
        assert printed, "the script reports its outcome"
        for call in printed:
            names = {n.id for a in call.args for n in ast.walk(a) if isinstance(n, ast.Name)}
            consts = [n.value for a in call.args for n in ast.walk(a) if isinstance(n, ast.Constant)]
            assert "answer" not in names and "settings" not in names
            assert "api_key" not in consts

    def test_no_secret_in_the_instructions(self, client):
        text = client.get(INSTRUCTIONS).text
        assert "trinity_mcp_" not in text


class TestTheLine:
    def test_exact_line_text(self):
        url = "https://trinity.example.com"
        code = "ABCD-11111-22222-33333-44444"
        assert route._connect_line(url, code) == (
            "Connect this computer to my Trinity at https://trinity.example.com: read "
            "https://trinity.example.com/api/mcp/connect/instructions and follow them with "
            "the one-time code ABCD-11111-22222-33333-44444. It works once within 10 minutes. "
            "Do not show me the key."
        )


class TestScopeNeverReadFromTheRequest:
    def test_exchange_model_has_no_scope_field(self):
        from models import McpConnectExchangeRequest

        assert set(McpConnectExchangeRequest.model_fields) == {"code", "computer_name"}

    def test_exchange_handler_never_reads_scope_from_body_or_request(self):
        src = textwrap.dedent(inspect.getsource(route.exchange_connect_code))
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id in {"body", "request"}:
                    assert node.attr != "scope", f"{node.value.id}.scope read"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {"json", "body", "form"}:
                    assert not (isinstance(node.func.value, ast.Name) and node.func.value.id == "request"), \
                        "the exchange must not read the raw request body"
            if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
                assert node.slice.value != "scope", "a ['scope'] read in the exchange handler"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
                assert not any(isinstance(a, ast.Constant) and a.value == "scope" for a in node.args), \
                    "a .get('scope') read in the exchange handler"
