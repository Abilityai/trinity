"""Connect my computer: the instructions route, the pasted line and the
scope guard (ent#1912, CP3).

The app is built from ``routers.mcp_connect`` alone (never ``import main``).
"""

from __future__ import annotations

import ast
import inspect
import textwrap

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

from routers import mcp_connect as route  # noqa: E402
from services import mcp_connect_service as svc  # noqa: E402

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
        assert "POST http://testserver/api/mcp/connect" in text
        assert 'INSTANCE = "http://testserver"' in text

    def test_configured_frontend_url_wins(self, client, monkeypatch):
        monkeypatch.setenv("FRONTEND_URL", "https://trinity.example.com/")
        text = client.get(INSTRUCTIONS).text
        assert "POST https://trinity.example.com/api/mcp/connect" in text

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
