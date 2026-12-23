"""trinity-enterprise#1382: a denied MCP tool, written the Claude way, is denied
on OpenCode too.

Guardrails and the Tool access profiles name MCP tools the Claude way:
`mcp__<server>__<tool>`, or `mcp__<server>` for a whole server. OpenCode names
the same tool `<server>_<tool>` (packages/opencode/src/mcp/catalog.ts:117-119
at v1.18.32: each half with every character outside [a-zA-Z0-9_-] turned into
`_`). Before this, every `mcp__…` name was logged as unmapped and the tool stayed
on offer, so a profile that removes the Trinity send tools removed nothing from
an OpenCode turn's own tool list (the backend routes still refuse them).

Measured on opencode-ai 1.18.32 against a stub model with a local MCP server:
`tools: {"s_echo": false}` takes that one tool out of the request and
`tools: {"s_*": false}` takes every tool of server `s`.

Related flows: docs/memory/feature-flows/opencode-runtime.md
"""
from __future__ import annotations

import json
import logging
import os

import pytest

from agent_server.services import opencode_runtime  # noqa: E402
from agent_server.services._runtime_config import (  # noqa: E402
    OPENCODE_TOOL_IDS,
    map_disallowed_to_opencode,
    merged_disallowed_tools,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("name, ids", [
    # one tool
    ("mcp__s__echo", ["s_echo"]),
    ("mcp__trinity__send_message", ["trinity_send_message"]),
    ("mcp__my-srv__get_page", ["my-srv_get_page"]),
    # a whole server, both Claude spellings
    ("mcp__s", ["s_*"]),
    ("mcp__s__*", ["s_*"]),
    # OpenCode's character rule, applied to each half
    ("mcp__my.srv__a.b", ["my_srv_a_b"]),
    # `__` inside a name is ambiguous: every reading is denied
    ("mcp__a__b__t", ["a_b__t", "a__b_t"]),
])
def test_an_mcp_name_maps_to_the_opencode_id(name, ids):
    assert map_disallowed_to_opencode([name]) == (ids, [])


@pytest.mark.parametrize("name", [
    "mcp__", "mcp____echo", "mcp__s__", "mcp__*", "mcp__s__ec*", "mcp__s*__echo",
])
def test_an_mcp_name_with_no_opencode_spelling_stays_unmapped(name):
    assert map_disallowed_to_opencode([name]) == ([], [name])


def test_the_claude_names_map_as_before():
    names = sorted(OPENCODE_TOOL_IDS)
    ids, unmapped = map_disallowed_to_opencode(names)
    assert unmapped == []
    assert set(ids) == {i for mapped in OPENCODE_TOOL_IDS.values() for i in mapped}
    assert map_disallowed_to_opencode(["NotebookEdit"]) == ([], ["NotebookEdit"])


def test_every_tool_access_profile_name_maps():
    """The profiles' enforced lists are what the Guardrails pane writes; on
    OpenCode each Trinity tool on them is `trinity_<tool>`, the name the backend
    already rewrites `mcp__trinity__` to for this runtime."""
    from services import tool_access_profiles as profiles

    for key, bundle in profiles.BUNDLES.items():
        ids, unmapped = map_disallowed_to_opencode(list(bundle.disallowed_tools))
        assert unmapped == [], key
        assert ids == ["trinity_" + n.removeprefix(profiles.MCP_PREFIX) for n in bundle.disallowed_tools], key
    sends, _ = map_disallowed_to_opencode([profiles.mcp_name(t) for t in profiles.SEND_TOOLS])
    assert sends == ["trinity_" + t for t in profiles.SEND_TOOLS]


def _turn_config(monkeypatch, tmp_path, disallowed):
    monkeypatch.setattr(opencode_runtime, "_opencode_root", lambda: str(tmp_path / "oc"))
    monkeypatch.setattr(opencode_runtime, "_shared_config_dir", lambda: str(tmp_path / "shared"))
    monkeypatch.setattr(opencode_runtime, "_load_guardrails", lambda: {"disallowed_tools": disallowed})
    monkeypatch.setattr(opencode_runtime, "_is_read_only", lambda: False)
    turn_dir = opencode_runtime._prepare_turn_config("exec-1382", None, None, env={})
    with open(os.path.join(turn_dir, "opencode", "opencode.json")) as fh:
        return json.load(fh)


def test_the_turn_config_hides_the_denied_mcp_tools(monkeypatch, tmp_path, caplog):
    disallowed = ["Bash", "mcp__trinity__send_message", "mcp__github", "mcp__s__", "NotebookEdit"]
    with caplog.at_level(logging.WARNING, logger=opencode_runtime.logger.name):
        config = _turn_config(monkeypatch, tmp_path, disallowed)
    assert config["tools"] == {"bash": False, "trinity_send_message": False, "github_*": False}
    warning = " ".join(r.getMessage() for r in caplog.records)
    # what cannot be mapped is still named, never dropped
    assert "mcp__s__" in warning and "NotebookEdit" in warning
    assert "mcp__trinity__send_message" not in warning and "mcp__github" not in warning


def test_the_claude_spawn_list_is_unchanged():
    """Claude Code, Codex and Gemini read `merged_disallowed_tools` directly;
    the mapping happens only on the OpenCode side."""
    merged = merged_disallowed_tools({"disallowed_tools": ["mcp__trinity__send_message", "mcp__s"]})
    assert merged[:2] == ["mcp__trinity__send_message", "mcp__s"]
