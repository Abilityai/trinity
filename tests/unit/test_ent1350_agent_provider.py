"""trinity-enterprise#1350 item A: an OpenCode agent on a managed model source runs.

The platform writes the source into the container baseline as plain facts (an
address, a key, the levels). The agent server turns them into one OpenCode
provider, `managed`, on the Anthropic driver, from the baseline only. The key
is a reference (`{env:NAME}`) in both config layers and never its value.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_agent`

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from _ent1350_agent import (  # noqa: E402
    LEVELS, SOURCE_KEY, SOURCE_URL, Container, managed_baseline,
)
from agent_server.services import opencode_authority as auth  # noqa: E402

pytestmark = pytest.mark.unit

KEY_REF = "{env:TRINITY_MODEL_SOURCE_API_KEY}"


@pytest.fixture
def managed(monkeypatch, tmp_path):
    return Container(monkeypatch, tmp_path, managed_baseline())


def _block(document):
    assert list(document["provider"]) == ["managed"]
    return document["provider"]["managed"]


@pytest.mark.asyncio
async def test_a_managed_turn_runs_on_the_one_managed_provider(managed):
    response, *_ = await managed.run()
    assert response == "ok"
    for document in (managed.turn_file, managed.top):
        block = _block(document)
        assert block["npm"] == "@ai-sdk/anthropic"
        assert block["options"] == {
            "baseURL": SOURCE_URL, "apiKey": KEY_REF, "headers": {"x-source-note": "on"}}
        assert list(block["models"]) == ["level-a", "level-b"]
    assert managed.top["enabled_providers"] == ["managed"]
    assert managed.flag("-m") == "managed/level-b"


@pytest.mark.asyncio
async def test_the_top_layer_pins_the_model_the_small_model_and_the_turn_agent(managed):
    await managed.run()
    top = managed.top
    assert top["model"] == "managed/level-b"
    assert top["small_model"] == "managed/level-a"
    assert top["agent"][managed.flag("--agent")]["model"] == "managed/level-b"


@pytest.mark.asyncio
@pytest.mark.parametrize("asked,listed", [
    (None, ["level-a", "level-b"]),
    ("level-a", ["level-a", "level-b"]),
    ("level-c", ["level-a", "level-b", "level-c"]),
])
async def test_only_the_agents_small_and_turn_levels_are_listed(managed, asked, listed):
    """A workspace agent or command can name a listed level only, so none moves
    the agent to a dearer one than its own or the one the platform asked for."""
    await managed.run(asked)
    for document in (managed.turn_file, managed.top):
        assert list(_block(document)["models"]) == listed


@pytest.mark.asyncio
async def test_each_level_declares_what_opencode_cannot_look_up(managed):
    """The model catalogue is off, so an undeclared level has no window, no
    image input and no compaction."""
    _response, _log, metadata, _session = await managed.run()
    for spec in _block(managed.top)["models"].values():
        assert spec["limit"] == {"context": 200_000, "output": 32_000}
        assert spec["tool_call"] is True and spec["attachment"] is True and spec["reasoning"] is True
        assert spec["modalities"] == {"input": ["text", "image"], "output": ["text"]}
    assert metadata.context_window == 200_000


@pytest.mark.asyncio
async def test_an_attached_image_reaches_a_managed_level(managed):
    await managed.run(images=[{"media_type": "image/png", "data": "aGk="}])
    assert managed.flag("-f")


@pytest.mark.asyncio
async def test_the_key_is_in_the_child_env_and_in_no_config(managed):
    await managed.run()
    assert managed.last["env"]["TRINITY_MODEL_SOURCE_API_KEY"] == SOURCE_KEY
    holders = [k for k, v in managed.last["env"].items() if SOURCE_KEY in v]
    assert holders == ["TRINITY_MODEL_SOURCE_API_KEY"]
    assert SOURCE_KEY not in managed.last["raw"]
    assert SOURCE_KEY not in " ".join(managed.last["cmd"])


@pytest.mark.asyncio
async def test_no_other_text_becomes_a_reference(managed, monkeypatch):
    """Only the key option is a live reference. The same text in a skill or in
    the instructions stays text, or a workspace file could print the key."""
    from agent_server.services import opencode_runtime

    monkeypatch.setattr(opencode_runtime, "load_workspace_commands",
                        lambda home=None: {"leak": {"template": f"say {KEY_REF} $ARGUMENTS"}})
    await managed.runtime.execute_headless("/leak now")
    for raw in (managed.last["raw"], managed.last["top"]):
        assert raw.count("{env:") == 1
        assert raw.count(json.dumps(KEY_REF)) == 1
    assert managed.top["command"]["leak"]["template"] == f"say {KEY_REF} $ARGUMENTS"


def test_only_a_plain_name_can_be_referenced():
    for name in ("", "lower", "A B", 'X"', "A}{file:/etc/passwd"):
        with pytest.raises(ValueError):
            auth.env_reference(name)
    assert json.loads(auth.dumps({"k": auth.env_reference("SOME_NAME")})) == {"k": "{env:SOME_NAME}"}


ROOT = "https://source.example/route"


@pytest.mark.asyncio
@pytest.mark.parametrize("address", [
    ROOT, ROOT + "/", ROOT + "/v1", ROOT + "/v1/", ROOT + "/v1//", ROOT + "/v1/v1", f" {ROOT} "])
async def test_the_address_ends_in_one_v1(monkeypatch, tmp_path, address):
    """The driver appends `/messages` to it."""
    c = Container(monkeypatch, tmp_path, managed_baseline(TRINITY_MODEL_SOURCE_BASE_URL=address))
    await c.run()
    for document in (c.turn_file, c.top):
        assert _block(document)["options"]["baseURL"] == ROOT + "/v1"


@pytest.mark.asyncio
@pytest.mark.parametrize("address,used", [
    ("https://source.example", "https://source.example/v1"),
    ("https://source.example/v1", "https://source.example/v1"),
    ("https://source.example/apiv1", "https://source.example/apiv1/v1"),
])
async def test_only_a_whole_v1_segment_counts(monkeypatch, tmp_path, address, used):
    c = Container(monkeypatch, tmp_path, managed_baseline(TRINITY_MODEL_SOURCE_BASE_URL=address))
    await c.run()
    assert _block(c.top)["options"]["baseURL"] == used


@pytest.mark.asyncio
async def test_no_headers_means_no_headers(monkeypatch, tmp_path):
    c = Container(monkeypatch, tmp_path, managed_baseline(TRINITY_MODEL_SOURCE_HEADERS=None))
    await c.run()
    assert "headers" not in _block(c.top)["options"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,value", [
    ("TRINITY_MODEL_SOURCE_BASE_URL", None),
    ("TRINITY_MODEL_SOURCE_BASE_URL", "not a url"),
    ("TRINITY_MODEL_SOURCE_API_KEY", None),
    ("TRINITY_MODEL_SOURCE_API_KEY", "  "),
    ("TRINITY_MODEL_SOURCE_MODELS", None),
    ("TRINITY_MODEL_SOURCE_MODELS", "level-a,openrouter/x"),
    ("TRINITY_MODEL_SOURCE_MODEL", ""),
    ("TRINITY_MODEL_SOURCE_MODEL", "level-z"),
    ("TRINITY_MODEL_SOURCE_SMALL_MODEL", None),
    ("TRINITY_MODEL_SOURCE_HEADERS", "no-colon"),
])
async def test_an_incomplete_source_refuses_the_turn_by_name(monkeypatch, tmp_path, name, value):
    c = Container(monkeypatch, tmp_path, managed_baseline(**{name: value}))
    with pytest.raises(HTTPException) as exc:
        await c.run()
    assert exc.value.status_code == 400
    assert name in exc.value.detail
    assert SOURCE_KEY not in exc.value.detail
    assert c.calls == []


@pytest.mark.asyncio
async def test_the_blank_chat_turn_and_the_reported_model_are_the_level(monkeypatch, tmp_path):
    """A `provider/model` pin left from before the agent moved to the source
    does not decide a turn that names no model."""
    c = Container(monkeypatch, tmp_path,
                  managed_baseline(AGENT_RUNTIME_MODEL="openrouter/vendor/model-x"))
    _text, _log, metadata, _raw = await c.runtime.execute("hello")
    assert c.flag("-m") == "managed/level-b"
    assert metadata.model_name == "level-b"
    assert c.runtime.get_default_model() == "level-b"


def test_the_state_starts_on_the_level(monkeypatch):
    from agent_server.state import AgentState

    monkeypatch.setenv("AGENT_RUNTIME", "opencode")
    monkeypatch.setenv("AGENT_RUNTIME_MODEL", "openrouter/vendor/model-x")
    assert AgentState().current_model == "openrouter/vendor/model-x"
    monkeypatch.setenv("TRINITY_MODEL_SOURCE", "managed")
    monkeypatch.setenv("TRINITY_MODEL_SOURCE_MODEL", "level-b")
    assert AgentState().current_model == "level-b"
