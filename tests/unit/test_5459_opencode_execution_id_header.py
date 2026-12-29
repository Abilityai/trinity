"""#5459: an OpenCode turn's Trinity MCP calls carry that turn's execution id.

`trinity_mcp` writes the Trinity entry's `X-Trinity-Execution-Id` in Claude's
form, `${TRINITY_EXECUTION_ID:-manual}`. OpenCode resolves `{env:NAME}` and
leaves `${…}` as text, so before this every OpenCode call reached the MCP
server with a placeholder it rejects, and arrived with no execution id.

The turn config is written by `opencode_authority.dumps`, which escapes every
`{env:` it finds, so a plain string swap would be neutralised on write. The
translation goes through `env_reference`, the one path `dumps` writes as a live
reference.

Related flow: docs/memory/feature-flows/opencode-runtime.md
"""
from __future__ import annotations

import json

import pytest

from agent_server import mcp_validator as agent_mcp_validator  # noqa: E402
from agent_server.services import opencode_authority, opencode_mcp, opencode_runtime  # noqa: E402
from agent_server.services import trinity_mcp  # noqa: E402
from agent_server.services.opencode_runtime import OpenCodeRuntime  # noqa: E402
from services.mcp_validator import McpValidationError, validate_mcp_config  # noqa: E402

pytestmark = pytest.mark.unit

URL = "http://mcp-server:8080/mcp"
KEY = "trinity_mcp_abc123"
HEADER = "X-Trinity-Execution-Id"
LIVE = "{env:TRINITY_EXECUTION_ID}"
MARK = "trinity-env-reference-"


def _claude_entry(value: str = trinity_mcp.EXECUTION_ID_HEADER_VALUE) -> dict:
    return {
        "type": "http",
        "url": URL,
        "headers": {"Authorization": f"Bearer {KEY}", HEADER: value},
    }


def _written(home) -> dict:
    """What `trinity_mcp` itself writes into `.mcp.json`."""
    return json.loads((home / ".mcp.json").read_text())


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(trinity_mcp, "Path", lambda _p: tmp_path)
    assert trinity_mcp._inject_claude_mcp(URL, KEY) is True
    monkeypatch.setenv(opencode_mcp.ENV_MCP_CONFIG_PATH, str(tmp_path / ".mcp.json"))
    return tmp_path


# -- (a) the translation ------------------------------------------------------

def test_the_trinity_entry_gets_a_live_env_reference(home):
    mapped = opencode_mcp.map_mcp_servers(_written(home)["mcpServers"])
    headers = mapped["trinity"]["headers"]
    assert headers[HEADER] == opencode_authority.env_reference("TRINITY_EXECUTION_ID")
    assert headers["Authorization"] == f"Bearer {KEY}"

    text = opencode_authority.dumps({"mcp": mapped})
    assert json.loads(text)["mcp"]["trinity"]["headers"][HEADER] == LIVE
    assert f'"{HEADER}": "{LIVE}"' in text
    assert "${" not in text
    assert MARK not in text  # a leaked marker would pass the server's id regex


# -- (b) only the trinity entry, only the canonical literal --------------------

def test_another_server_with_the_same_header_is_copied_verbatim():
    mapped = opencode_mcp.map_mcp_servers({"other": _claude_entry()})
    assert mapped["other"]["headers"][HEADER] == trinity_mcp.EXECUTION_ID_HEADER_VALUE


@pytest.mark.parametrize("value", ["${TRINITY_EXECUTION_ID}", "fixed-id", "${OTHER:-manual}"])
def test_a_non_canonical_trinity_value_is_copied_verbatim(value):
    mapped = opencode_mcp.map_mcp_servers({"trinity": _claude_entry(value)})
    assert mapped["trinity"]["headers"][HEADER] == value


# -- (c) the written turn file ------------------------------------------------

def _turn_text(tmp_path, monkeypatch, execution_id: str, denied=None) -> str:
    monkeypatch.setattr(opencode_runtime, "_opencode_root", lambda: str(tmp_path / "oc"))
    turn_dir = opencode_runtime._prepare_turn_config(
        execution_id, "PROMPT", disallowed_tools=denied or [], read_only=False,
    )
    with open(f"{turn_dir}/opencode/opencode.json", encoding="utf-8") as fh:
        return fh.read()


def test_the_turn_file_holds_a_live_reference_and_the_denied_header(home, tmp_path, monkeypatch):
    text = _turn_text(tmp_path, monkeypatch, "exec-1", denied=["mcp__trinity__send_message"])
    entry = json.loads(text)["mcp"]["trinity"]
    assert entry["headers"][HEADER] == LIVE
    assert entry["headers"][opencode_mcp.DENIED_TOOLS_HEADER] == "send_message"
    assert f'"{HEADER}": "{LIVE}"' in text  # live, not the escaped `{env:`
    assert MARK not in text
    assert "manual" not in text


# -- (d) `.mcp.json` and its validator are unchanged ---------------------------

def test_the_mcp_json_form_is_unchanged_and_still_validates(home):
    raw = (home / ".mcp.json").read_text()
    assert _written(home)["mcpServers"]["trinity"]["headers"][HEADER] == "${TRINITY_EXECUTION_ID:-manual}"
    validate_mcp_config(raw)
    # The exact-match translation keys on the same literal the validator pins.
    assert trinity_mcp.EXECUTION_ID_HEADER_VALUE == agent_mcp_validator._TRINITY_EXEC_ID_VALUE


def test_the_opencode_form_is_still_refused_in_mcp_json():
    content = json.dumps({"mcpServers": {"trinity": _claude_entry(LIVE)}})
    with pytest.raises(McpValidationError):
        validate_mcp_config(content)


# -- (e) no id is written into the file ---------------------------------------

def test_two_turns_write_the_same_mcp_block(home, tmp_path, monkeypatch):
    a = json.loads(_turn_text(tmp_path, monkeypatch, "exec-a"))["mcp"]
    b = json.loads(_turn_text(tmp_path, monkeypatch, "exec-b"))["mcp"]
    assert a == b
    assert "exec-a" not in json.dumps(a)


# -- (f) the spawn env always carries an id -------------------------------------

class _Stop(Exception):
    pass


@pytest.mark.asyncio
async def test_the_spawn_env_carries_an_id_without_an_execution_id(monkeypatch, tmp_path):
    seen = {}

    def _capture(extra, *a, **k):
        seen.update(extra)
        raise _Stop

    monkeypatch.setattr(opencode_runtime, "_opencode_root", lambda: str(tmp_path))
    monkeypatch.setattr(opencode_runtime, "build_execution_env", _capture)
    monkeypatch.setattr(opencode_runtime, "current_managed_source", lambda: None)
    monkeypatch.setattr(opencode_runtime, "validate_provider_model", lambda m: m)
    with pytest.raises(_Stop):
        await OpenCodeRuntime()._execute_opencode(
            prompt="hi", model=None, system_prompt=None, session_id=None,
            timeout_seconds=5, execution_id=None,
        )
    assert seen.get("TRINITY_EXECUTION_ID")
