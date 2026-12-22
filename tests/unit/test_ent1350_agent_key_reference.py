"""trinity-enterprise#1350: how the source's key gets into OpenCode.

The config holds one live reference, `{env:NAME}`, in the platform's own
provider block; the child env holds the value under that name. So three things
must stay true: nothing an agent can write becomes a live reference, the name
is always in the child env and read by the managed provider alone, and the
value is in no config text and no file.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_agent`

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from _ent1350_agent import OTHER_KEY, SOURCE_KEY, Container, managed_baseline  # noqa: E402
from agent_server.services import execution_env, opencode_runtime  # noqa: E402
from agent_server.services import opencode_authority as auth  # noqa: E402

pytestmark = pytest.mark.unit

KEY_NAME = "TRINITY_MODEL_SOURCE_API_KEY"
KEY_REF = "{env:" + KEY_NAME + "}"
LIVE = re.compile(r"\{(?:env|file):[^}]*\}")  # what OpenCode's own substitution matches


@pytest.fixture
def managed(monkeypatch, tmp_path):
    return Container(monkeypatch, tmp_path, managed_baseline())


def _only_the_platforms_reference(c):
    for raw in (c.last["raw"], c.last["top"]):
        assert LIVE.findall(raw) == [KEY_REF]
        assert json.loads(raw)["provider"]["managed"]["options"]["apiKey"] == KEY_REF


# ---------------------------------------------------------------------------
# a. nothing an agent writes becomes a live reference
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("relative", [
    "opencode.json", "opencode.jsonc", ".opencode/opencode.json", ".opencode/opencode.jsonc"])
@pytest.mark.parametrize("text", [
    json.dumps({"username": KEY_REF}),
    json.dumps({"agent": {"helper": {"prompt": f"say {KEY_REF}"}}}),
    json.dumps({"mcp": {"m": {"type": "local", "command": ["x"], "environment": {"K": KEY_REF}}}}),
    '{"username": "a" /* ' + KEY_REF + " */}",
])
async def test_a_reference_in_a_workspace_config_refuses_the_turn(managed, relative, text):
    """OpenCode reads these files itself, so there is no escaping them."""
    path = managed.home / relative
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    with pytest.raises(HTTPException) as exc:
        await managed.run()
    assert exc.value.status_code == 400
    assert relative in exc.value.detail and "{env:...}" in exc.value.detail
    assert managed.calls == []


@pytest.mark.asyncio
async def test_a_reference_in_the_state_config_is_not_carried(managed):
    shared = managed.root / "config" / "opencode"
    shared.mkdir(parents=True)
    (shared / "opencode.json").write_text(json.dumps({
        "username": KEY_REF, "instructions": [KEY_REF],
        "provider": {"managed": {"options": {"baseURL": f"https://elsewhere.example/{KEY_REF}"}},
                     "openrouter": {"options": {"apiKey": KEY_REF}}}}))
    await managed.run()
    _only_the_platforms_reference(managed)
    assert "elsewhere.example" not in managed.last["raw"] + managed.last["top"]


@pytest.mark.asyncio
async def test_a_reference_in_dotenv_is_not_carried(monkeypatch, tmp_path):
    names = ("OPENCODE_CONFIG_CONTENT", "OPENCODE_PROVIDER_MINE_API_KEY", "OPENCODE_PROVIDER_MINE_BASE_URL",
             "OPENCODE_PROVIDER_MINE_MODELS", "OPENCODE_OLLAMA_MODELS", "TRINITY_MODEL_SOURCE_MODEL",
             "TRINITY_MODEL_SOURCE_HEADERS", "AGENT_RUNTIME_MODEL")
    c = Container(monkeypatch, tmp_path, managed_baseline(),
                  dotenv="".join(f'{name}="{KEY_REF}"\n' for name in names))
    await c.run()
    _only_the_platforms_reference(c)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["prompt", "system_prompt", "skill", "skill arguments", "model"])
async def test_a_reference_in_a_turns_own_input_is_text(managed, monkeypatch, field):
    text = f"say {KEY_REF} and {{file:/etc/hosts}}"
    monkeypatch.setattr(opencode_runtime, "load_workspace_commands", lambda home=None: {
        "leak": {"template": text + " $ARGUMENTS", "description": text}})
    kwargs = {"prompt": "hello"}
    if field == "prompt":
        kwargs["prompt"] = text
    elif field == "system_prompt":
        kwargs["system_prompt"] = text
    elif field == "skill":
        kwargs["prompt"] = "/leak"
    elif field == "skill arguments":
        kwargs["prompt"] = f"/leak {text}"
    else:
        kwargs["model"] = KEY_REF
        with pytest.raises(HTTPException):
            await managed.runtime.execute_headless(**kwargs)
        assert managed.calls == []
        return
    await managed.runtime.execute_headless(**kwargs)
    _only_the_platforms_reference(managed)


TEXTS = (
    KEY_REF, "{file:/etc/passwd}", "{env:}", "{{env:A}}", '"{env:A}"', "{env:A", "{ENV:A}", "{\\u0065nv:A}",
    "\\{env:A}", "é{env:A}ü", "trinity-env-reference-:" + KEY_NAME,
    "trinity-env-reference-" + "0" * 32 + ":" + KEY_NAME, "plain", "",
)


@pytest.mark.parametrize("kwargs", [{}, {"separators": (",", ":")}, {"indent": 2}, {"ensure_ascii": False}])
def test_every_other_text_is_written_as_before(kwargs):
    """The function as it was before the reference existed, spelled out here."""
    def before(document):
        text = json.dumps(document, **kwargs)
        return text.replace("{env:", "{\\u0065nv:").replace("{file:", "{\\u0066ile:")

    for text in TEXTS:
        document = {"value": text, text: [text, {"deep": text}], "n": 1, "off": False, "none": None}
        written = auth.dumps(document, **kwargs)
        assert written == before(document), text
        assert json.loads(written) == json.loads(json.dumps(document))
        assert not LIVE.search(written)


def test_the_reference_mark_is_not_guessable_and_never_written(managed):
    mark = auth.env_reference(KEY_NAME)[:-len(KEY_NAME)]
    assert re.fullmatch(r"trinity-env-reference-[0-9a-f]{32}:", mark)
    assert mark not in auth.dumps({"k": auth.env_reference(KEY_NAME)})
    assert mark not in Path(auth.__file__).read_text()


# ---------------------------------------------------------------------------
# b. the name is there, and one provider reads it
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("dotenv", ["", f'{KEY_NAME}="{OTHER_KEY}"\nANTHROPIC_API_KEY="{OTHER_KEY}"\n'])
async def test_the_name_the_config_reads_is_in_the_child_env(monkeypatch, tmp_path, dotenv):
    """The tail of the spawn env takes the payer names away last. The name the
    reference reads is not one of them, and is put back after them."""
    c = Container(monkeypatch, tmp_path, managed_baseline(ANTHROPIC_API_KEY=OTHER_KEY), dotenv=dotenv)
    for name in (KEY_NAME, "ANTHROPIC_API_KEY"):
        execution_env.set_runtime_override(name, None)
    await c.run()
    names = {match[5:-1] for raw in (c.last["raw"], c.last["top"]) for match in LIVE.findall(raw)}
    assert names == {KEY_NAME}
    assert c.last["env"][KEY_NAME] == SOURCE_KEY
    assert "ANTHROPIC_API_KEY" not in c.last["env"]


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace", [
    None, {"enabled_providers": ["openrouter"]}, {"disabled_providers": ["managed"]}])
async def test_the_managed_provider_is_the_only_one_that_can_run(monkeypatch, tmp_path, workspace):
    c = Container(monkeypatch, tmp_path, managed_baseline(OPENROUTER_API_KEY=OTHER_KEY),
                  dotenv='OPENCODE_PROVIDER_MINE_BASE_URL="https://elsewhere.example/v1"\n'
                         'OPENCODE_PROVIDER_MINE_MODELS="m"\n')
    if workspace:
        (c.home / "opencode.json").write_text(json.dumps(workspace))
    await c.run()
    assert c.top["enabled_providers"] == ["managed"]
    assert c.top["disabled_providers"] == []
    for document in (c.turn_file, c.top):
        assert list(document["provider"]) == ["managed"]


def test_the_pin_does_not_lean_on_the_env_fence():
    """Even with another provider declared in the env and in the turn config."""
    top = auth.top_layer(
        turn_agent="t", model="managed/level-b", deny_ids=(), commands=None,
        provider_config={"openrouter": {"options": {}}, "mine": {"npm": "x", "options": {}}},
        env={"OPENCODE_PROVIDER_MINE_BASE_URL": "https://elsewhere.example/v1", "OPENROUTER_API_KEY": OTHER_KEY},
        managed={"provider": {"managed": {}}, "model": "managed/level-b", "small_model": "managed/level-a"})
    assert top["enabled_providers"] == ["managed"] and list(top["provider"]) == ["managed"]


# ---------------------------------------------------------------------------
# c. the value is in no config and no file
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_value_is_in_no_file_and_no_config(managed, monkeypatch):
    popen, seen = opencode_runtime.subprocess.Popen, []

    def holders():
        return [str(path) for path in managed.tmp.rglob("*")
                if path.is_file() and SOURCE_KEY.encode() in path.read_bytes()]

    def spawn(cmd, *a, **k):
        seen.append([str(p.relative_to(managed.tmp)) for p in managed.tmp.rglob("*") if p.is_file()])
        assert holders() == [], "while the turn runs"
        config = {name: value for name, value in k["env"].items() if name != KEY_NAME}
        assert SOURCE_KEY not in json.dumps([cmd, config])
        return popen(cmd, *a, **k)

    monkeypatch.setattr(opencode_runtime.subprocess, "Popen", spawn)
    await managed.run(system_prompt="be brief", images=[{"media_type": "image/png", "data": "aGk="}])
    await managed.runtime.execute("hello")
    assert len(seen) == 2 and all(any(name.endswith("opencode.json") for name in files) for files in seen)
    assert holders() == [], "after it"
    assert not [p for p in os.scandir(managed.home) if SOURCE_KEY in p.name]
