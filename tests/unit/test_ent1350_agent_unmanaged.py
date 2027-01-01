"""trinity-enterprise#1350: an agent that is on no managed model source runs
exactly as before — agent-server half.

`fixtures/ent1350_agent_unmanaged_golden.json` was captured from the agent
server as it was before that change: the spawn env, the argv, the per-turn
OpenCode file, the top layer and the names refused from `.env`, for OpenCode
agents on each other payer, and the spawn env of the other runtimes. Every
case is compared byte for byte.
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
    OTHER_KEY, Container, error_event, normalised,
)
from agent_server.services import execution_env  # noqa: E402

pytestmark = pytest.mark.unit

GOLDEN_FILE = Path(__file__).parent / "fixtures" / "ent1350_agent_unmanaged_golden.json"

_BASE = {"AGENT_RUNTIME": "opencode", "PATH": "/usr/bin"}
# What an agent may write in its own `.env`; none of it marks the container.
_LOOKALIKE = (
    'TRINITY_MODEL_SOURCE="managed"\n'
    'TRINITY_MODEL_SOURCE_BASE_URL="https://elsewhere.example/v1"\n'
    'TRINITY_MODEL_SOURCE_API_KEY="mine"\n'
    'TRINITY_MODEL_SOURCE_CODES="allowance_used_up"\n'
)
CASES = {
    "openrouter": (dict(_BASE, OPENROUTER_API_KEY=OTHER_KEY), "", "openrouter/vendor/model-x", {}),
    "openrouter_in_dotenv": (dict(_BASE), f'OPENROUTER_API_KEY="{OTHER_KEY}"\nCANARY="1"\n',
                             "openrouter/vendor/model-x", {}),
    "anthropic": (dict(_BASE, ANTHROPIC_API_KEY=OTHER_KEY), "", "anthropic/claude-sonnet-5", {}),
    "ollama": (dict(_BASE, OPENCODE_DEFAULT_PROVIDER_BASE_URL="http://ollama.example:11434"), "",
               "ollama/model-y", {}),
    # The address is the container's (an agent's `.env` cannot set one,
    # trinity-enterprise#1385); the key still comes from `.env`.
    "own_provider": (dict(_BASE, OPENCODE_PROVIDER_MANAGED_BASE_URL="https://own.example/v1"),
                     f'OPENCODE_PROVIDER_MANAGED_API_KEY="{OTHER_KEY}"\n', "managed/model-z", {}),
    "lookalike": (dict(_BASE, ANTHROPIC_API_KEY=OTHER_KEY, AGENT_RUNTIME_MODEL="anthropic/claude-sonnet-5"),
                  _LOOKALIKE, None, {}),
    "native_tool_names": (dict(_BASE, ANTHROPIC_API_KEY=OTHER_KEY), "", "anthropic/claude-sonnet-5",
                          {"disallowed_tools": ["WebSearch", "webfetch"]}),
}
_OTHER_DOTENV = _LOOKALIKE + (
    f'ANTHROPIC_API_KEY="{OTHER_KEY}"\nOPENROUTER_API_KEY="{OTHER_KEY}"\n'
    'OPENCODE_PROVIDER_X_BASE_URL="https://own.example/v1"\nANTHROPIC_AUTH_TOKEN="t"\n')
OTHER_RUNTIMES = {
    "claude": {"AGENT_RUNTIME": "claude-code", "CLAUDE_CODE_OAUTH_TOKEN": "sub"},
    "claude_managed": {"AGENT_RUNTIME": "claude-code", "TRINITY_MODEL_SOURCE": "managed",
                       "ANTHROPIC_AUTH_TOKEN": "source", "ANTHROPIC_API_KEY": "",
                       "ANTHROPIC_BASE_URL": "https://source.example/route"},
    "codex": {"AGENT_RUNTIME": "codex", "OPENAI_API_KEY": "k"},
    "gemini": {"AGENT_RUNTIME": "gemini-cli", "GEMINI_API_KEY": "k"},
    "codex_with_marker": {"AGENT_RUNTIME": "codex", "TRINITY_MODEL_SOURCE": "managed"},
}
ERRORS = {
    "403_with_a_bracket": error_event("Not allowed here. [allowance_used_up]", 403),
    "401": error_event("bad key", 401),
    "429": error_event("Slow down. [allowance_used_up]", 429),
    "500": error_event("It broke. [allowance_used_up]", 500),
}


async def capture_case(container, model, guardrails):
    container.guardrails = guardrails
    await container.run(model, execution_id="turn-1")
    return normalised(container)


async def capture_error(container, line):
    container.out = {"stdout": [line], "stderr": "", "rc": 1}
    with pytest.raises(HTTPException) as exc:
        await container.run("anthropic/claude-sonnet-5")
    return {"status": exc.value.status_code, "detail": exc.value.detail}


def capture_env(monkeypatch, tmp_path, baseline):
    env_file = tmp_path / "other.env"
    env_file.write_text(_OTHER_DOTENV)
    monkeypatch.setattr(execution_env, "INITIAL_ENV", dict(baseline))
    monkeypatch.setattr(execution_env, "_RUNTIME_OVERRIDES", {})
    return {"env": execution_env.build_execution_env({"X": "1"}, env_file=env_file),
            "refused": execution_env.refused_env_names(env_file)}


def check(section, case, value):
    """Compare with the golden. A deliberate change to what every agent gets
    rewrites it: run this file with ENT1350_WRITE_GOLDEN=1 and read the diff."""
    golden = json.loads(GOLDEN_FILE.read_text()) if GOLDEN_FILE.exists() else {}
    if os.environ.get("ENT1350_WRITE_GOLDEN") == "1":
        golden.setdefault(section, {})[case] = value
        GOLDEN_FILE.write_text(json.dumps(golden, indent=1, sort_keys=True) + "\n")
    assert value == golden[section][case]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(CASES))
async def test_an_unmanaged_opencode_turn_is_unchanged(monkeypatch, tmp_path, case):
    baseline, dotenv, model, guardrails = CASES[case]
    container = Container(monkeypatch, tmp_path, baseline, dotenv=dotenv)
    check("turns", case, await capture_case(container, model, guardrails))


@pytest.mark.parametrize("case", sorted(OTHER_RUNTIMES))
def test_another_runtimes_spawn_env_is_unchanged(monkeypatch, tmp_path, case):
    check("envs", case, capture_env(monkeypatch, tmp_path, OTHER_RUNTIMES[case]))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(ERRORS))
async def test_an_unmanaged_refusal_reads_as_before(monkeypatch, tmp_path, case):
    """A bracketed code means nothing without the platform's marker."""
    container = Container(monkeypatch, tmp_path, dict(_BASE, ANTHROPIC_API_KEY=OTHER_KEY),
                          dotenv=_LOOKALIKE)
    check("errors", case, await capture_error(container, ERRORS[case]))
