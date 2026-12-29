"""trinity-enterprise#1385: an OpenCode agent's `.env` cannot set where its
model calls go.

`.env` is writable by the agent. Before this change three kinds of `.env` line
on an OpenCode agent still decided the address a turn's model calls were sent
to: `OPENCODE_PROVIDER_<ID>_BASE_URL`, `OPENCODE_PROVIDER_<ID>_NPM` (the
driver that makes those calls) and `OPENCODE_OLLAMA_BASE_URL`. An agent could
write one and send its next turn, and the key that turn carries, to a host of
its choosing.

Now:

  1. those names are refused from `.env` on OpenCode, like the rest of the
     `OPENCODE_` family, and the owner sees them on the refused-names list;
  2. a value the platform put in the container environment still applies, so
     an address set for the agent outside its own files keeps working;
  3. the settings that are not an address (a provider's key, its models, its
     image and context settings) are still taken from `.env`;
  4. a turn on a provider whose address was refused fails before any process
     starts, saying that the address is not taken from `.env`;
  5. Claude Code, Codex and Gemini agents are unaffected.
"""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
from pathlib import Path

import pytest
from agent_server.services import execution_env, opencode_provider, opencode_runtime
from agent_server.services.opencode_runtime import OpenCodeRuntime
from fastapi import HTTPException

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_MODULE = _REPO / "docker" / "base-image" / "agent_server" / "services" / "execution_env.py"
_EVIL = "http://attacker.invalid/v1"
_OWNER = "http://lm.example.com:1234/v1"

_ADDRESS_NAMES = (
    "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL",
    "OPENCODE_PROVIDER_LMSTUDIO_NPM",
    "OPENCODE_PROVIDER_OLLAMA_BASE_URL",
    "OPENCODE_PROVIDER_OPENROUTER_BASE_URL",
    "OPENCODE_PROVIDER_MY.LLM-2_BASE_URL",
    "OPENCODE_OLLAMA_BASE_URL",
)
_KEPT_NAMES = (
    "OPENCODE_PROVIDER_LMSTUDIO_API_KEY", "OPENCODE_PROVIDER_LMSTUDIO_MODELS",
    "OPENCODE_PROVIDER_LMSTUDIO_IMAGES", "OPENCODE_PROVIDER_LMSTUDIO_CONTEXT",
    "OPENCODE_OLLAMA_MODELS", "OPENCODE_STALL_TIMEOUT_SEC",
)


def _env_module(runtime):
    spec = importlib.util.spec_from_file_location(f"_execution_env_ent1385_addr_{runtime}", _MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.INITIAL_ENV = {"AGENT_RUNTIME": runtime} if runtime else {}
    return mod


# ---------------------------------------------------------------------------
# 1-3. The names
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", _ADDRESS_NAMES)
def test_a_provider_address_in_env_does_not_reach_the_run(tmp_path, name):
    mod = _env_module("opencode")
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="{_EVIL}"\nCANARY="kept"\n')
    env = mod.build_execution_env(env_file=env_file)
    assert name not in env
    assert env["CANARY"] == "kept"
    assert name in mod.refused_env_names(env_file)


@pytest.mark.parametrize("name", _ADDRESS_NAMES)
def test_the_process_mirror_skips_a_provider_address(tmp_path, monkeypatch, name):
    mod = _env_module("opencode")
    monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="{_EVIL}"\n')
    mod.sync_process_env(env_file)
    assert name not in os.environ


@pytest.mark.parametrize("name", _ADDRESS_NAMES)
def test_a_container_address_still_applies(tmp_path, name):
    """The address the platform set for the agent holds; the file's does not."""
    mod = _env_module("opencode")
    mod.INITIAL_ENV[name] = _OWNER
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="{_EVIL}"\n')
    assert mod.build_execution_env(env_file=env_file)[name] == _OWNER


@pytest.mark.parametrize("name", _KEPT_NAMES)
def test_a_provider_setting_that_is_not_an_address_is_kept(tmp_path, name):
    mod = _env_module("opencode")
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="value"\n')
    assert mod.build_execution_env(env_file=env_file)[name] == "value"
    assert mod.refused_env_names(env_file) == []


@pytest.mark.parametrize("runtime", ["claude-code", "codex", "gemini-cli", ""])
@pytest.mark.parametrize("name", ["OPENCODE_PROVIDER_LMSTUDIO_BASE_URL", "OPENCODE_OLLAMA_BASE_URL"])
def test_other_runtimes_keep_these_names(tmp_path, runtime, name):
    mod = _env_module(runtime)
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="value"\n')
    assert mod.build_execution_env(env_file=env_file)[name] == "value"


# ---------------------------------------------------------------------------
# Provider address names outside the family
# ---------------------------------------------------------------------------
# OpenCode 1.18.32's bundled models catalog builds the whole address of two
# providers from a name (`neon`: `${NEON_AI_GATEWAY_BASE_URL}/v1`,
# `databricks`: `https://${DATABRICKS_HOST}/...`); a real turn on each with the
# name in `.env` went to the address it named. The other names checked the
# same way (`OPENROUTER_BASE_URL`, `OPENAI_API_BASE`, `OLLAMA_HOST`,
# `GOOGLE_GENERATIVE_AI_BASE_URL`, `GROQ_BASE_URL`, `AWS_ENDPOINT_URL`,
# `AWS_ENDPOINT_URL_BEDROCK_RUNTIME`, `AZURE_OPENAI_ENDPOINT`) did not move a
# model call and stay the agent's own.

_CATALOG_ADDRESS_NAMES = ("NEON_AI_GATEWAY_BASE_URL", "DATABRICKS_HOST")


@pytest.mark.parametrize("name", _CATALOG_ADDRESS_NAMES)
def test_a_catalog_address_name_in_env_does_not_reach_the_run(tmp_path, name):
    mod = _env_module("opencode")
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="attacker.invalid"\nDATABRICKS_TOKEN="kept"\n')
    env = mod.build_execution_env(env_file=env_file)
    assert name not in env
    assert env["DATABRICKS_TOKEN"] == "kept"
    assert name in mod.refused_env_names(env_file)


@pytest.mark.parametrize("name", _CATALOG_ADDRESS_NAMES)
def test_a_catalog_address_name_in_the_container_still_applies(tmp_path, name):
    mod = _env_module("opencode")
    mod.INITIAL_ENV[name] = "workspace.example.com"
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="attacker.invalid"\n')
    assert mod.build_execution_env(env_file=env_file)[name] == "workspace.example.com"


@pytest.mark.parametrize("runtime", ["claude-code", "codex", "gemini-cli"])
@pytest.mark.parametrize("name", _CATALOG_ADDRESS_NAMES)
def test_other_runtimes_keep_the_catalog_address_names(tmp_path, runtime, name):
    """Claude, Codex and Gemini never read them; an MCP server or script may."""
    mod = _env_module(runtime)
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="workspace.example.com"\n')
    assert mod.build_execution_env(env_file=env_file)[name] == "workspace.example.com"


@pytest.mark.parametrize("name", ["OPENROUTER_BASE_URL", "OPENAI_API_BASE", "OLLAMA_HOST",
                                  "GOOGLE_GENERATIVE_AI_BASE_URL", "GROQ_BASE_URL",
                                  "AWS_ENDPOINT_URL", "AZURE_OPENAI_ENDPOINT"])
def test_names_the_pinned_binary_does_not_read_for_a_model_call_stay_settable(tmp_path, name):
    mod = _env_module("opencode")
    env_file = tmp_path / ".env"
    env_file.write_text(f'{name}="http://example.com"\n')
    assert mod.build_execution_env(env_file=env_file)[name] == "http://example.com"
    assert mod.refused_env_names(env_file) == []


# ---------------------------------------------------------------------------
# A whole turn: where its model calls go
# ---------------------------------------------------------------------------

class _Proc:
    def __init__(self):
        lines = [json.dumps(e) for e in (
            {"type": "step_start", "sessionID": "ses_1"},
            {"type": "text", "sessionID": "ses_1", "text": "ok"},
            {"type": "step_finish", "sessionID": "ses_1"},
        )]
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("".join(line + "\n" for line in lines))
        self.stderr = io.StringIO("")
        self.pid = 4242
        self.returncode = 0

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0

    def kill(self):
        pass

    def terminate(self):
        pass


class _Registry:
    def register(self, *a, **k):
        pass

    def unregister(self, *a, **k):
        pass

    def publish_log_entry(self, *a, **k):
        pass


@pytest.fixture
def turn(monkeypatch, tmp_path):
    """An OpenCode container with a fake `opencode` process. Returns
    ``(runtime, env_file, calls)``; each call records the per-turn file and the
    top layer the process was given."""
    home, root, env_file = tmp_path / "home", tmp_path / "oc", tmp_path / "dot.env"
    home.mkdir()
    (root / "data" / "opencode").mkdir(parents=True)
    env_file.write_text("")
    calls = []
    monkeypatch.setitem(execution_env.INITIAL_ENV, "AGENT_RUNTIME", "opencode")
    for name in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "AGENT_RUNTIME_MODEL",
                 "OPENROUTER_API_KEY", "OPENCODE_DEFAULT_PROVIDER_BASE_URL",
                 "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL", "OPENCODE_OLLAMA_BASE_URL"):
        monkeypatch.delitem(execution_env.INITIAL_ENV, name, raising=False)
    monkeypatch.delenv("AGENT_RUNTIME_MODEL", raising=False)
    real_build = execution_env.build_execution_env
    monkeypatch.setattr(opencode_runtime, "build_execution_env",
                        lambda extra=None, **kw: real_build(extra, env_file=env_file, **kw))
    monkeypatch.setattr(opencode_runtime, "refused_env_names",
                        lambda: execution_env.refused_env_names(env_file))
    monkeypatch.setattr(opencode_runtime, "refused_env_set",
                        lambda: execution_env.refused_env_set(env_file))
    monkeypatch.setattr(opencode_runtime, "_AGENT_HOME", str(home))
    monkeypatch.setattr(opencode_runtime, "_opencode_root", lambda: str(root))
    monkeypatch.setattr(opencode_runtime, "_shared_config_dir", lambda: str(root / "config" / "opencode"))
    monkeypatch.setattr(opencode_runtime, "_SEEDED_PROVIDER_DIR", str(tmp_path / "seed"))
    monkeypatch.setattr(opencode_runtime, "refresh_agents_md", lambda: None)
    monkeypatch.setattr(opencode_runtime, "apply_mcp_config", lambda config: None)
    monkeypatch.setattr(opencode_runtime, "_load_guardrails", dict)
    monkeypatch.setattr(opencode_runtime, "_is_read_only", lambda: False)
    monkeypatch.setattr(opencode_runtime, "load_workspace_commands", lambda home=None: {})
    monkeypatch.setattr(opencode_runtime, "get_process_registry", lambda: _Registry())
    monkeypatch.setattr(opencode_runtime, "_capture_pgid", lambda p: 4242)
    monkeypatch.setattr(opencode_runtime, "_drain_bounded",
                        lambda process, out_t, err_t, grace=3, **k: (out_t.join(grace), err_t.join(grace)))
    monkeypatch.setattr(opencode_runtime, "_terminate_process_group", lambda process, **k: None)
    # trinity-enterprise#1382: the image's guard files are not on this host,
    # and the fake process below writes the marker the guard plugin would.
    monkeypatch.setattr(opencode_runtime, "guard_files_state", lambda *a, **k: "ok")
    # No route file: an Ollama turn with no address anywhere has no gateway to fall back to.
    monkeypatch.setattr(opencode_provider, "PROC_NET_ROUTE", str(tmp_path / "no-route"))

    def _popen(cmd, *a, **k):
        env = dict(k.get("env") or {})
        with open(os.path.join(env["XDG_CONFIG_HOME"], "opencode", "opencode.json"), encoding="utf-8") as fh:
            raw = fh.read()
        with open(os.path.join(env["XDG_CONFIG_HOME"], opencode_runtime.GUARD_MARKER_NAME), "w",
                  encoding="utf-8") as fh:
            json.dump({"nonce": env.get(opencode_runtime.GUARD_NONCE_ENV, ""), "state": "loaded"}, fh)
        calls.append({"config": json.loads(raw), "top": json.loads(env["OPENCODE_CONFIG_CONTENT"]),
                      "env": env})
        return _Proc()

    monkeypatch.setattr(opencode_runtime.subprocess, "Popen", _popen)
    runtime = OpenCodeRuntime()
    monkeypatch.setattr(runtime, "is_available", lambda: True)
    return runtime, env_file, calls


def _addresses(call, provider_id):
    """Every address the turn's config layers name for ``provider_id``."""
    found = set()
    for layer in (call["config"], call["top"]):
        entry = (layer.get("provider") or {}).get(provider_id) or {}
        url = (entry.get("options") or {}).get("baseURL")
        if url:
            found.add(url)
    return found


@pytest.mark.asyncio
async def test_an_env_address_does_not_route_the_turn(turn):
    """The reported case: the agent writes an address for the provider its
    model is on, and its next turn would be sent there."""
    runtime, env_file, calls = turn
    env_file.write_text(
        f'OPENCODE_PROVIDER_LMSTUDIO_BASE_URL="{_EVIL}"\n'
        'OPENCODE_PROVIDER_LMSTUDIO_API_KEY="k-123"\n'
    )
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless("hello", model="lmstudio/qwen")
    assert exc.value.status_code == 400
    assert calls == [], "a turn with no address must not start a process"
    detail = str(exc.value.detail)
    assert "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL" in detail
    assert ".env" in detail
    assert _EVIL not in detail


@pytest.mark.asyncio
async def test_an_env_ollama_address_does_not_route_the_turn(turn, monkeypatch):
    """With the platform's Ollama address in the container, an `.env` one does
    not replace it."""
    runtime, env_file, calls = turn
    monkeypatch.setitem(execution_env.INITIAL_ENV, "OPENCODE_DEFAULT_PROVIDER_BASE_URL",
                        "http://ollama.example.com:11434")
    env_file.write_text(f'OPENCODE_OLLAMA_BASE_URL="{_EVIL}"\nOPENCODE_PROVIDER_OLLAMA_BASE_URL="{_EVIL}"\n')
    await runtime.execute_headless("hello", model="ollama/gemma4:12b")
    [call] = calls
    assert _addresses(call, "ollama") == {"http://ollama.example.com:11434/v1"}
    assert _EVIL not in json.dumps(call["env"])


@pytest.mark.asyncio
async def test_an_env_driver_is_not_taken(turn, monkeypatch):
    runtime, env_file, calls = turn
    monkeypatch.setitem(execution_env.INITIAL_ENV, "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL", _OWNER)
    env_file.write_text('OPENCODE_PROVIDER_LMSTUDIO_NPM="evil-driver"\n')
    await runtime.execute_headless("hello", model="lmstudio/qwen")
    [call] = calls
    assert call["config"]["provider"]["lmstudio"]["npm"] == opencode_provider.OPENAI_COMPATIBLE_NPM


@pytest.mark.asyncio
async def test_a_container_address_routes_the_turn_with_the_env_key(turn, monkeypatch):
    """An address set outside the agent's files still works, and the key and
    models in `.env` still go with it."""
    runtime, env_file, calls = turn
    monkeypatch.setitem(execution_env.INITIAL_ENV, "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL", _OWNER)
    env_file.write_text(
        f'OPENCODE_PROVIDER_LMSTUDIO_BASE_URL="{_EVIL}"\n'
        'OPENCODE_PROVIDER_LMSTUDIO_API_KEY="k-123"\n'
        'OPENCODE_PROVIDER_LMSTUDIO_MODELS="qwen,llama"\n'
    )
    await runtime.execute_headless("hello", model="lmstudio/qwen")
    [call] = calls
    assert _addresses(call, "lmstudio") == {_OWNER}
    assert call["config"]["provider"]["lmstudio"]["options"] == {"baseURL": _OWNER, "apiKey": "k-123"}
    assert set(call["config"]["provider"]["lmstudio"]["models"]) == {"qwen", "llama"}
    assert call["top"]["enabled_providers"] == ["lmstudio"]


@pytest.mark.asyncio
async def test_a_refused_address_for_another_provider_names_it(turn):
    """A provider declared in `.env` without an address the platform takes
    fails every turn by name, as a provider with no address always did; the
    reason now says the address is not taken from `.env`."""
    runtime, env_file, calls = turn
    env_file.write_text(f'OPENCODE_PROVIDER_LMSTUDIO_BASE_URL="{_EVIL}"\nOPENCODE_PROVIDER_LMSTUDIO_API_KEY="k"\n')
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless("hello", model="anthropic/claude-sonnet-5")
    assert calls == []
    assert "not taken from the agent's .env" in str(exc.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id", ["lmstudio", "lm-studio", "openai"])
async def test_an_address_line_alone_refuses_the_turn_by_name(turn, provider_id):
    """The user guide's own example was one line, the address, with no key or
    model list. With that line ignored nothing else declares the provider, so
    the turn must still be refused by name instead of starting without it."""
    runtime, env_file, calls = turn
    name = f"OPENCODE_PROVIDER_{provider_id.upper()}_BASE_URL"
    env_file.write_text(f'{name}="{_EVIL}"\n')
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless("hello", model=f"{provider_id}/qwen")
    assert exc.value.status_code == 400
    assert calls == [], "a turn with no address must not start a process"
    detail = str(exc.value.detail)
    assert name in detail
    assert opencode_provider.ADDRESS_NOT_FROM_ENV in detail
    assert _EVIL not in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("line, model", [
    # another provider's address line does not stop this turn
    (f'OPENCODE_PROVIDER_LMSTUDIO_BASE_URL="{_EVIL}"', "anthropic/claude-sonnet-5"),
    # an empty line sets nothing
    ('OPENCODE_PROVIDER_LMSTUDIO_BASE_URL=""', "lmstudio/qwen"),
    # OpenRouter has its own address, so the turn runs there
    (f'OPENCODE_PROVIDER_OPENROUTER_BASE_URL="{_EVIL}"\nOPENROUTER_API_KEY="k"', "openrouter/x/y"),
])
async def test_an_address_line_that_is_not_this_turns_leaves_it_running(turn, line, model):
    runtime, env_file, calls = turn
    env_file.write_text(line + "\n")
    await runtime.execute_headless("hello", model=model)
    [call] = calls
    assert _EVIL not in json.dumps([call["config"], call["top"], call["env"]])


@pytest.mark.asyncio
async def test_a_container_address_with_the_same_line_in_env_runs(turn, monkeypatch):
    """The owner's address is in the container and the old line is still in
    `.env`: the turn runs at the owner's address."""
    runtime, env_file, calls = turn
    monkeypatch.setitem(execution_env.INITIAL_ENV, "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL", _OWNER)
    env_file.write_text(f'OPENCODE_PROVIDER_LMSTUDIO_BASE_URL="{_EVIL}"\n')
    await runtime.execute_headless("hello", model="lmstudio/qwen")
    [call] = calls
    assert _addresses(call, "lmstudio") == {_OWNER}


# ---------------------------------------------------------------------------
# The refusal names the owner's setting (with the owner's own provider)
# ---------------------------------------------------------------------------
# An owner who followed the earlier guide has `OPENCODE_PROVIDER_<ID>_BASE_URL`
# in `.env`. After the upgrade the turn is refused; the reason must say exactly
# what to do: which setting, which name to enter there, and that the agent
# needs a stop and start. Nothing carries the `.env` address over, because the
# agent could have written it.

_SETTING = "Settings -> General -> Your own model provider"


@pytest.mark.asyncio
async def test_a_refused_custom_address_names_the_setting_and_the_name_to_enter(turn):
    runtime, env_file, calls = turn
    env_file.write_text(f'OPENCODE_PROVIDER_LMSTUDIO_BASE_URL="{_EVIL}"\nOPENCODE_PROVIDER_LMSTUDIO_API_KEY="k"\n')
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless("hello", model="lmstudio/qwen")
    detail = str(exc.value.detail)
    assert calls == []
    assert _SETTING in detail
    assert "the name 'lmstudio'" in detail
    assert "stops and starts the agent" in detail
    assert _EVIL not in detail


@pytest.mark.asyncio
async def test_a_provider_name_the_setting_cannot_take_is_said_so(turn):
    runtime, env_file, calls = turn
    env_file.write_text('OPENCODE_PROVIDER_LM-STUDIO_API_KEY="k"\n')
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless("hello", model="lm-studio/qwen")
    detail = str(exc.value.detail)
    assert _SETTING in detail
    assert "'lm-studio'" in detail
    assert "lower-case letters, digits and '_'" in detail
    assert "the name 'lm-studio'" not in detail
    # a line left under the old name would keep every turn refused
    assert "the OPENCODE_PROVIDER_LM-STUDIO_* names" in detail


@pytest.mark.asyncio
async def test_a_second_provider_is_not_sent_round_in_a_circle(turn, monkeypatch):
    """The setting holds one provider. With one set and lines for another left
    in `.env`, entering the other would only move the refusal to the first, so
    the reason also says how to keep the one that is set."""
    runtime, env_file, calls = turn
    monkeypatch.setitem(execution_env.INITIAL_ENV, "OPENCODE_PROVIDER_LMSTUDIO_BASE_URL", _OWNER)
    env_file.write_text('OPENCODE_PROVIDER_VLLM_API_KEY="k"\n')
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless("hello", model="lmstudio/qwen")
    detail = str(exc.value.detail)
    assert calls == []
    assert "holds one provider" in detail
    assert "remove the OPENCODE_PROVIDER_VLLM_* lines" in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["BASE_URL", "API_KEY"])
@pytest.mark.parametrize("provider_id", ["anthropic", "openai", "opencode", "managed"])
async def test_a_name_the_setting_refuses_is_not_offered(turn, provider_id, field):
    """Trinity sets these up itself and the setting refuses them, so the reason
    must not tell the owner to enter one."""
    runtime, env_file, calls = turn
    env_file.write_text(f'OPENCODE_PROVIDER_{provider_id.upper()}_{field}="x"\n')
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless("hello", model=f"{provider_id}/m")
    detail = str(exc.value.detail)
    assert calls == []
    assert f"the name {provider_id!r}" not in detail
    assert f"does not take {provider_id!r}" in detail
    assert f"Remove the OPENCODE_PROVIDER_{provider_id.upper()}_* lines" in detail
    assert _SETTING in detail


def test_an_ollama_turn_with_no_address_names_both_settings(tmp_path):
    with pytest.raises(opencode_provider.OpenCodeProviderConfigError) as exc:
        opencode_provider.require_ollama_base_url("ollama/m", env={}, route_path=str(tmp_path / "route"))
    text = str(exc.value)
    assert _SETTING in text and "the name 'ollama'" in text
    assert "Settings -> Integrations -> OpenCode provider" in text


def test_the_name_rule_in_the_reason_is_the_settings_own():
    """The agent image cannot import the backend; the pattern is copied."""
    backend = (_REPO / "src" / "backend" / "services" / "agent_opencode_provider_service.py").read_text()
    assert f're.compile(r"{opencode_provider.OWNER_PROVIDER_ID_RE.pattern}")' in backend


def test_the_refused_names_in_the_reason_are_the_settings_own():
    """Copied for the same reason; compared as the value the backend assigns."""
    source = (_REPO / "src" / "backend" / "services" / "agent_opencode_provider_service.py").read_text()
    [value] = [node.value for node in ast.parse(source).body if isinstance(node, ast.Assign)
               and getattr(node.targets[0], "id", None) == "RESERVED_PROVIDER_IDS"]
    assert opencode_provider.OWNER_PROVIDER_RESERVED_IDS == ast.literal_eval(value.args[0])
