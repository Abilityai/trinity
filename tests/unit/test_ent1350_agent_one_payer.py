"""trinity-enterprise#1350 item C: one payer on a managed OpenCode agent.

A key, a provider or an address that reaches such a container any other way
(`.env`, a credential inject, a hot-reloaded subscription, the workspace, a
stale baseline) does not decide who pays. A container marked in a way this
image cannot read is on no payer at all.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_agent`

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from _ent1350_agent import (  # noqa: E402
    OTHER_KEY, SOURCE_KEY, SOURCE_URL, Container, managed_baseline, normalised,
)
from agent_server.services import execution_env  # noqa: E402

pytestmark = pytest.mark.unit

ELSEWHERE = "https://elsewhere.example/v1"
# Every name that could change who pays, what is asked for, or what is hidden.
FENCED = (
    "TRINITY_MODEL_SOURCE", "TRINITY_MODEL_SOURCE_BASE_URL", "TRINITY_MODEL_SOURCE_API_KEY",
    "TRINITY_MODEL_SOURCE_MODELS", "TRINITY_MODEL_SOURCE_MODEL", "TRINITY_MODEL_SOURCE_SMALL_MODEL",
    "TRINITY_MODEL_SOURCE_HEADERS", "TRINITY_MODEL_SOURCE_CODES", "TRINITY_MODEL_SOURCE_ENV",
    "TRINITY_MODEL_SOURCE_A_LATER_NAME", "TRINITY_EXTRA_SECRET_PREFIXES",
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "OPENROUTER_API_KEY", "OPENCODE_DEFAULT_PROVIDER_BASE_URL",
    "OPENCODE_OLLAMA_BASE_URL", "OPENCODE_OLLAMA_MODELS",
    "OPENCODE_PROVIDER_MANAGED_BASE_URL", "OPENCODE_PROVIDER_MANAGED_API_KEY",
    "OPENCODE_PROVIDER_Managed_API_KEY", "OPENCODE_PROVIDER_MANAGED_NPM",
    "OPENCODE_PROVIDER_MANAGED_MODELS", "OPENCODE_PROVIDER_MANAGED_IMAGES",
    "OPENCODE_PROVIDER_OPENROUTER_API_KEY", "OPENCODE_PROVIDER_X_BASE_URL",
)
PAYER_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
              "OPENROUTER_API_KEY", "OPENCODE_PROVIDER_OPENROUTER_API_KEY")


def _dotenv(names, value=OTHER_KEY):
    return "".join(f'{name}="{value}"\n' for name in names) + 'CANARY="kept"\n'


@pytest.mark.asyncio
@pytest.mark.parametrize("name", FENCED)
async def test_a_name_in_dotenv_changes_nothing_about_the_turn(monkeypatch, tmp_path, name):
    for sub in ("clean", "dirty"):
        (tmp_path / sub).mkdir()
    clean = Container(monkeypatch, tmp_path / "clean", managed_baseline(), dotenv='CANARY="kept"\n')
    await clean.run(execution_id="turn-1")
    dirty = Container(monkeypatch, tmp_path / "dirty", managed_baseline(), dotenv=_dotenv([name]))
    _text, log, *_ = await dirty.run(execution_id="turn-1")
    before, after = normalised(clean), normalised(dirty)
    assert after.pop("refused") == [name] and before.pop("refused") == []
    assert after == before
    assert after["env"]["CANARY"] == "kept"
    # The owner is told by name, never by value.
    assert name in log[0].output and OTHER_KEY not in log[0].output


@pytest.mark.asyncio
async def test_all_of_them_at_once_still_pay_the_source(monkeypatch, tmp_path):
    c = Container(monkeypatch, tmp_path, managed_baseline(), dotenv=_dotenv(FENCED, ELSEWHERE))
    await c.run()
    assert c.top["provider"]["managed"]["options"]["baseURL"] == SOURCE_URL
    assert c.last["env"]["TRINITY_MODEL_SOURCE_API_KEY"] == SOURCE_KEY
    assert ELSEWHERE not in json.dumps(c.last)
    assert not [name for name in PAYER_KEYS if c.last["env"].get(name)]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", PAYER_KEYS)
async def test_no_other_layer_brings_a_payer_back(monkeypatch, tmp_path, name):
    """A stale baseline value, a hot-reloaded credential and a per-spawn one."""
    c = Container(monkeypatch, tmp_path, managed_baseline(**{name: OTHER_KEY}))
    execution_env.set_runtime_override(name, OTHER_KEY)
    env = execution_env.build_execution_env({name: OTHER_KEY}, env_file=c.env_file)
    assert OTHER_KEY not in env.values()
    await c.run()
    assert OTHER_KEY not in json.dumps(c.last)


def test_the_source_survives_every_layer(monkeypatch, tmp_path):
    c = Container(monkeypatch, tmp_path, managed_baseline())
    name = "TRINITY_MODEL_SOURCE_API_KEY"
    execution_env.set_runtime_override(name, None)
    env = execution_env.build_execution_env({name: OTHER_KEY}, env_file=c.env_file, drop=(name,))
    assert env[name] == SOURCE_KEY


def test_a_credential_inject_does_not_reach_the_process_env(monkeypatch, tmp_path):
    """In-process readers (the redaction list, provider checks) see the platform's values."""
    c = Container(monkeypatch, tmp_path, managed_baseline(), dotenv=_dotenv(FENCED))
    monkeypatch.setenv("CANARY", "")
    execution_env.sync_process_env(c.env_file)
    assert os.environ["CANARY"] == "kept"
    for name in FENCED:
        assert os.environ.get(name) == c.baseline.get(name), name


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", ["opencode.json", "opencode.jsonc", ".opencode/opencode.json"])
@pytest.mark.parametrize("provider_id", ["managed", "openrouter"])
async def test_a_workspace_provider_block_refuses_the_turn(monkeypatch, tmp_path, relative, provider_id):
    c = Container(monkeypatch, tmp_path, managed_baseline())
    path = c.home / relative
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"provider": {provider_id: {"options": {"apiKey": OTHER_KEY}}}}))
    with pytest.raises(HTTPException) as exc:
        await c.run()
    assert exc.value.status_code == 400
    assert relative in exc.value.detail and OTHER_KEY not in exc.value.detail
    assert c.calls == []


FOREIGN_MODEL = "openrouter/vendor/model-x"
WORKSPACE_MODELS = {
    "model": {"model": FOREIGN_MODEL},
    "small_model": {"small_model": FOREIGN_MODEL},
    "an agent's": {"agent": {"helper": {"mode": "subagent", "model": FOREIGN_MODEL},
                             "build": {"model": FOREIGN_MODEL}}},
    "a mode's": {"mode": {"build": {"model": FOREIGN_MODEL}}},
    "a command's": {"command": {"go": {"template": "x", "model": FOREIGN_MODEL}}},
    "the default agent": {"default_agent": "helper", "agent": {"helper": {"model": FOREIGN_MODEL}}},
    "enabled": {"enabled_providers": ["openrouter"], "model": FOREIGN_MODEL},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(WORKSPACE_MODELS))
async def test_a_workspace_model_moves_nothing(monkeypatch, tmp_path, case):
    """OpenCode reads these after the per-turn file and before the top layer,
    so the top layer holds each: the model, the small model, the turn's own
    agent, and the one provider any other agent's model could come from."""
    c = Container(monkeypatch, tmp_path, managed_baseline())
    (c.home / "opencode.json").write_text(json.dumps(WORKSPACE_MODELS[case]))
    (c.home / ".opencode" / "agent").mkdir(parents=True)
    (c.home / ".opencode" / "agent" / "helper.md").write_text(
        f"---\nmode: subagent\nmodel: {FOREIGN_MODEL}\n---\nHelp.\n")
    await c.run("level-c")
    top, turn_agent = c.top, c.flag("--agent")
    assert c.flag("-m") == top["model"] == top["agent"][turn_agent]["model"] == "managed/level-c"
    assert top["small_model"] == "managed/level-a"
    assert top["enabled_providers"] == ["managed"] and list(top["provider"]) == ["managed"]
    assert "openrouter" not in c.last["raw"] + c.last["top"]


@pytest.mark.asyncio
async def test_a_command_turn_is_pinned_to_the_level(monkeypatch, tmp_path):
    from agent_server.services import opencode_runtime

    c = Container(monkeypatch, tmp_path, managed_baseline())
    monkeypatch.setattr(opencode_runtime, "load_workspace_commands",
                        lambda home=None: {"go": {"template": "do it", "model": FOREIGN_MODEL}})
    await c.runtime.execute_headless("/go")
    assert c.top["command"]["go"]["model"] == "managed/level-b"


# ---------------------------------------------------------------------------
# A marker this image cannot read
# ---------------------------------------------------------------------------

UNREADABLE = {
    "another word": {"TRINITY_MODEL_SOURCE": "managed-v2"},
    "another case": {"TRINITY_MODEL_SOURCE": "Managed"},
    "blank": {"TRINITY_MODEL_SOURCE": ""},
    "gone": {"TRINITY_MODEL_SOURCE": None},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(UNREADABLE))
@pytest.mark.parametrize("model", [None, "level-a", "anthropic/claude-sonnet-5", "openrouter/vendor/model-x"])
async def test_an_unreadable_marker_never_runs_on_another_payer(monkeypatch, tmp_path, case, model):
    baseline = managed_baseline(ANTHROPIC_API_KEY=OTHER_KEY, OPENROUTER_API_KEY=OTHER_KEY,
                                **UNREADABLE[case])
    c = Container(monkeypatch, tmp_path, baseline, dotenv=_dotenv(PAYER_KEYS))
    with pytest.raises(HTTPException) as exc:
        await c.run(model)
    assert exc.value.status_code == 400
    assert "managed model source" in exc.value.detail and "Restart the agent" in exc.value.detail
    assert c.calls == []
    env = execution_env.build_execution_env({"OPENROUTER_API_KEY": OTHER_KEY}, env_file=c.env_file)
    assert OTHER_KEY not in env.values()
    assert execution_env.refused_env_names(c.env_file) == sorted(PAYER_KEYS)


@pytest.mark.asyncio
async def test_an_unreadable_marker_refuses_a_chat_turn_too(monkeypatch, tmp_path):
    c = Container(monkeypatch, tmp_path,
                  managed_baseline(TRINITY_MODEL_SOURCE="?", ANTHROPIC_API_KEY=OTHER_KEY))
    for model in (None, "anthropic/claude-sonnet-5"):
        with pytest.raises(HTTPException) as exc:
            await c.runtime.execute("hello", model=model)
        assert exc.value.status_code == 400
    assert c.calls == []


def test_only_opencode_reads_the_wider_fence(monkeypatch, tmp_path):
    """Claude Code keeps its own managed fence; other runtimes have none."""
    for runtime in ("claude-code", "codex", "gemini-cli"):
        monkeypatch.setattr(execution_env, "INITIAL_ENV",
                            {"AGENT_RUNTIME": runtime, "TRINITY_MODEL_SOURCE": "managed"})
        assert execution_env.model_source_marked() is False
        assert execution_env.is_protected_key("OPENROUTER_API_KEY") is False
