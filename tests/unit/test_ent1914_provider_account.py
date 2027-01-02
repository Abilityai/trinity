"""trinity-enterprise#1914: on an OpenCode agent, the account, project, region
or instance of the turn's model provider comes from the owner's setting or the
container, not from the agent's files.

  1. every name the pinned OpenCode reads for the turn's provider is held: the
     container's value applies and the `.env` one does not, whichever of a
     provider's several names each of them uses;
  2. a turn whose `.env` sets such a name while neither the owner nor the
     container gives that value is refused before any process starts, naming the
     variable and the setting and never the value;
  3. so is a turn whose entry for its provider in OpenCode's `auth.json` names
     an account;
  4. the owner's value (`OPENCODE_PROVIDER_<ID>_<FIELD>` in the container env,
     written by the backend) is what the turn gets;
  5. an Azure turn uses the Azure key;
  6. the owner sees the names on the ignored-names list.

And what must not change: a turn on another provider keeps these names for the
agent's own tools, a provider with no such name anywhere runs, a plain key
entry in `auth.json` works, the other runtimes and an agent on a managed model
source are untouched, and so is a provider the owner gave an address.

The backend half (saving the setting, writing it to the container) is
`test_ent1914_owner_provider_account.py`.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest
from agent_server.services import execution_env, opencode_authority, opencode_provider
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _ent1350_agent import Container, managed_baseline  # noqa: E402
from test_ent1385_env_provider_address import turn  # noqa: E402,F401 (the fake-process fixture)

pytestmark = pytest.mark.unit

# Obvious stand-ins: A is the container's or the owner's, B the agent's file.
_A, _B = "value-a", "value-b-from-the-file"
_SETTING = "Settings -> General -> Your own model provider"

_PROJECT = ("GOOGLE_VERTEX_PROJECT", "GOOGLE_CLOUD_PROJECT", "GCP_PROJECT", "GCLOUD_PROJECT")
_LOCATION = ("GOOGLE_VERTEX_LOCATION", "GOOGLE_CLOUD_LOCATION", "VERTEX_LOCATION")

#: Written out here, not read from the module: model, then each value as
#: (the owner's field, the names OpenCode reads for it).
_PROVIDERS = {
    "azure": ("azure/gpt-5-nano", [("RESOURCE", ("AZURE_RESOURCE_NAME",))]),
    "azure-cognitive-services": (
        "azure-cognitive-services/gpt-5.4", [("RESOURCE", ("AZURE_COGNITIVE_SERVICES_RESOURCE_NAME",))]),
    "amazon-bedrock": ("amazon-bedrock/moonshotai.kimi-k2.5", [("REGION", ("AWS_REGION",))]),
    "google-vertex": ("google-vertex/gemini-2.5-flash-lite", [("PROJECT", _PROJECT), ("LOCATION", _LOCATION)]),
    "google-vertex-anthropic": (
        "google-vertex-anthropic/claude-sonnet-4-6@default", [("PROJECT", _PROJECT), ("LOCATION", _LOCATION)]),
    "snowflake-cortex": ("snowflake-cortex/claude-sonnet-4-6", [("ACCOUNT", ("SNOWFLAKE_ACCOUNT",))]),
    "cloudflare-ai-gateway": (
        "cloudflare-ai-gateway/anthropic/claude-sonnet-4.6",
        [("ACCOUNT", ("CLOUDFLARE_ACCOUNT_ID",)), ("GATEWAY", ("CLOUDFLARE_GATEWAY_ID",))]),
    "gitlab": (
        "gitlab/duo-chat-opus-5",
        [("INSTANCE_URL", ("GITLAB_INSTANCE_URL",)), ("AI_GATEWAY_URL", ("GITLAB_AI_GATEWAY_URL",))]),
    "cloudflare-workers-ai": ("cloudflare-workers-ai/m", [(None, ("CLOUDFLARE_ACCOUNT_ID",))]),
    "infomaniak": ("infomaniak/google/gemma-4-31B-it", [(None, ("INFOMANIAK_PRODUCT_ID",))]),
    "sap-ai-core": (
        "sap-ai-core/gpt-5-nano", [(None, ("AICORE_DEPLOYMENT_ID",)), (None, ("AICORE_RESOURCE_GROUP",))]),
    "watsonx": ("watsonx/ibm/granite-4-h-small", [(None, ("WATSONX_AI_PROJECT_ID",))]),
    "salad-cloud": ("salad-cloud/qwen3.6-35b-a3b", [(None, ("SALAD_CLOUD_BASE_URL",))]),
}
_NAMES = [(pid, name) for pid, (_m, values) in _PROVIDERS.items() for _f, names in values for name in names]
_OWNER_VALUES = [(pid, field, names) for pid, (_m, values) in _PROVIDERS.items()
                 for field, names in values if field]
_ALL_NAMES = sorted({name for _pid, name in _NAMES} | {"GOOGLE_VERTEX_ENDPOINT"})


def _owner_name(provider_id, field):
    return f"OPENCODE_PROVIDER_{provider_id.upper().replace('-', '_')}_{field}"


@pytest.fixture
def agent(turn, monkeypatch):  # noqa: F811 (the imported fixture)
    """``turn``, with none of these names in the container, an empty record of
    ignored names, and setters for the container and OpenCode's `auth.json`."""
    runtime, env_file, calls = turn
    keys = ("ANTHROPIC_API_KEY", "AZURE_API_KEY", "AZURE_COGNITIVE_SERVICES_API_KEY")
    for name in [*_ALL_NAMES, *keys, *[n for n in execution_env.INITIAL_ENV if n.startswith("OPENCODE_PROVIDER_")]]:
        monkeypatch.delitem(execution_env.INITIAL_ENV, name, raising=False)
    monkeypatch.setattr(execution_env, "_REFUSED_AT_SPAWN", {})
    monkeypatch.setattr(execution_env, "_REFUSED_FAMILY_COUNT", 0)
    monkeypatch.setattr(execution_env, "_REFUSED_TRUNCATED", False)

    class Agent:
        started = calls

        @staticmethod
        def container(**values):
            for name, value in values.items():
                monkeypatch.setitem(execution_env.INITIAL_ENV, name, value)

        @staticmethod
        def env(**values):
            env_file.write_text("".join(f"{execution_env.format_env_line(k, v)}\n" for k, v in values.items()))

        @staticmethod
        def auth(entries):
            data = env_file.parent / "oc" / "data" / "opencode"
            (data / "auth.json").write_text(json.dumps(entries))

        @staticmethod
        async def run(model):
            """The one started turn."""
            before = len(calls)
            await runtime.execute_headless("hello", model=model)
            [call] = calls[before:]
            return call

        @staticmethod
        async def refused(model):
            """The reason of a turn that started nothing."""
            with pytest.raises(HTTPException) as exc:
                await runtime.execute_headless("hello", model=model)
            assert exc.value.status_code == 400
            assert calls == [], "a refused turn must not start a process"
            return str(exc.value.detail)

    return Agent


def _dump(call):
    return json.dumps([call["env"], call["config"], call["top"]])


def _others(provider_id, name):
    """The container's value for every other thing this provider needs."""
    _model, values = _PROVIDERS[provider_id]
    return {names[0]: "other-a" for _field, names in values if name not in names}


# ---------------------------------------------------------------------------
# 1. The container's value holds
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id, name", _NAMES)
async def test_the_containers_value_applies_and_the_files_does_not(agent, provider_id, name):
    agent.container(**{name: _A}, **_others(provider_id, name))
    agent.env(**{name: _B})
    call = await agent.run(_PROVIDERS[provider_id][0])
    assert call["env"][name] == _A
    assert _B not in _dump(call)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id", ["google-vertex", "google-vertex-anthropic"])
@pytest.mark.parametrize("names", [_PROJECT, _LOCATION])
async def test_a_file_name_that_ranks_above_the_containers_is_left_out(agent, provider_id, names):
    """OpenCode takes the first of several names, in an order that differs per
    provider, so holding only the name the container also has is not enough."""
    for own in names:
        for other in names:
            if own == other:
                continue
            with pytest.MonkeyPatch.context() as mp:
                mp.setitem(execution_env.INITIAL_ENV, own, _A)
                for name, value in _others(provider_id, own).items():
                    mp.setitem(execution_env.INITIAL_ENV, name, value)
                agent.env(**{other: _B})
                call = await agent.run(_PROVIDERS[provider_id][0])
            assert call["env"][own] == _A
            assert other not in call["env"], (own, other)
            assert _B not in _dump(call)


@pytest.mark.asyncio
async def test_the_agents_own_model_is_judged_when_a_turn_names_none(agent, monkeypatch):
    agent.container(AGENT_RUNTIME_MODEL="amazon-bedrock/moonshotai.kimi-k2.5", AWS_REGION=_A)
    monkeypatch.setenv("AGENT_RUNTIME_MODEL", "amazon-bedrock/moonshotai.kimi-k2.5")
    agent.env(AWS_REGION=_B)
    call = await agent.run(None)
    assert call["env"]["AWS_REGION"] == _A


@pytest.mark.asyncio
async def test_an_empty_line_in_the_file_does_not_take_the_containers_value_away(agent):
    agent.container(AWS_REGION=_A)
    agent.env(AWS_REGION="")
    call = await agent.run("amazon-bedrock/moonshotai.kimi-k2.5")
    assert call["env"]["AWS_REGION"] == _A


# ---------------------------------------------------------------------------
# 2. Only the file has it: refused by name
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id, name", [*_NAMES, ("google-vertex", "GOOGLE_VERTEX_ENDPOINT")])
async def test_a_value_only_the_file_has_refuses_the_turn_by_name(agent, provider_id, name):
    agent.container(**_others(provider_id, name if name != "GOOGLE_VERTEX_ENDPOINT" else "GOOGLE_VERTEX_PROJECT"))
    agent.env(**{name: _B})
    detail = await agent.refused(_PROVIDERS[provider_id][0])
    assert name in detail
    assert repr(provider_id) in detail
    assert _SETTING in detail
    assert "stops and starts the agent" in detail
    assert _B not in detail


@pytest.mark.asyncio
async def test_the_refusal_names_only_what_has_no_value(agent):
    """Two values, one given: the reason is about the other one."""
    agent.container(OPENCODE_PROVIDER_CLOUDFLARE_AI_GATEWAY_ACCOUNT=_A)
    agent.env(CLOUDFLARE_ACCOUNT_ID=_B, CLOUDFLARE_GATEWAY_ID=_B)
    detail = await agent.refused("cloudflare-ai-gateway/anthropic/claude-sonnet-4.6")
    assert "CLOUDFLARE_GATEWAY_ID" in detail
    assert "CLOUDFLARE_ACCOUNT_ID" not in detail
    assert _A not in detail and _B not in detail

    # a value nobody gave is not in it either: OpenCode has a default for it
    agent.env(GOOGLE_CLOUD_PROJECT=_B)
    detail = await agent.refused("google-vertex/gemini-2.5-flash-lite")
    assert "no project set" in detail and "location" not in detail


@pytest.mark.asyncio
async def test_the_containers_vertex_endpoint_counts_as_its_project(agent):
    """OpenCode reads it in the project's place."""
    agent.container(GOOGLE_VERTEX_ENDPOINT=_A)
    agent.env(GOOGLE_CLOUD_PROJECT=_B)
    call = await agent.run("google-vertex/xai/grok-4.20-reasoning")
    assert call["env"]["GOOGLE_VERTEX_ENDPOINT"] == _A
    assert "GOOGLE_CLOUD_PROJECT" not in call["env"]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id", [pid for pid, (_m, values) in _PROVIDERS.items() if not values[0][0]])
async def test_a_provider_with_no_owner_field_is_sent_to_the_address_setting(agent, provider_id):
    """The setting has no field for it, so the reason must not say to enter one."""
    model, values = _PROVIDERS[provider_id]
    agent.env(**{values[0][1][0]: _B})
    detail = await agent.refused(model)
    assert _SETTING in detail
    assert "full address" in detail


# ---------------------------------------------------------------------------
# 3. The account in OpenCode's own sign-in file
# ---------------------------------------------------------------------------

_AUTH = [
    ("azure", {"type": "api", "key": "k", "metadata": {"resourceName": _B}}),
    ("azure", {"type": "oauth", "refresh": "", "access": "", "expires": 0, "accountId": _B}),
    ("snowflake-cortex", {"type": "api", "key": "k", "metadata": {"account": _B}}),
    ("snowflake-cortex", {"type": "oauth", "refresh": "", "access": "", "expires": 0, "accountId": _B}),
    ("cloudflare-ai-gateway", {"type": "api", "key": "k", "metadata": {"accountId": _B}}),
    ("cloudflare-ai-gateway", {"type": "api", "key": "k", "metadata": {"gatewayId": _B}}),
    ("cloudflare-workers-ai", {"type": "api", "key": "k", "metadata": {"accountId": _B}}),
    # a value that is not text names an account as much as text does
    ("azure", {"type": "api", "key": "k", "metadata": {"resourceName": [_B]}}),
    ("azure", {"type": "api", "key": "k", "metadata": {"resourceName": 7}}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True], ids=["no-container-value", "container-value"])
@pytest.mark.parametrize("provider_id, entry", _AUTH)
async def test_an_account_in_the_sign_in_file_refuses_the_turn(agent, provider_id, entry, held):
    """The sign-in file is checked on its own, whatever `.env` holds."""
    model, values = _PROVIDERS[provider_id]
    if held:
        agent.container(**{names[0]: _A for _field, names in values})
    agent.auth({provider_id: entry})
    detail = await agent.refused(model)
    assert "auth.json" in detail
    assert repr(provider_id) in detail
    assert _SETTING in detail
    assert _B not in detail and _A not in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("model, entries", [
    # a plain key entry is the agent's own key, as before
    ("azure/gpt-5-nano", {"azure": {"type": "api", "key": "azure-key-placeholder"}}),
    ("azure/gpt-5-nano", {"azure": {"type": "api", "key": "azure-key-placeholder", "metadata": {}}}),
    ("azure/gpt-5-nano", {"azure": {"type": "api", "key": "k", "metadata": {"resourceName": ""}}}),
    # another provider's entry does not stop this turn
    ("amazon-bedrock/m", {"azure": {"type": "api", "key": "k", "metadata": {"resourceName": "x"}}}),
    ("openrouter/x/y", {"azure": {"type": "api", "key": "k", "metadata": {"resourceName": "x"}},
                        "openrouter": {"type": "api", "key": "k"}}),
])
async def test_a_sign_in_file_with_no_account_for_this_turn_runs(agent, model, entries):
    agent.container(AZURE_RESOURCE_NAME=_A, OPENROUTER_API_KEY="k")
    agent.auth(entries)
    await agent.run(model)


# ---------------------------------------------------------------------------
# 4. The owner's value
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("in_container", [False, True], ids=["owner-only", "owner-over-container"])
@pytest.mark.parametrize("provider_id, field, names", _OWNER_VALUES)
async def test_the_owners_value_is_what_the_turn_gets(agent, provider_id, field, names, in_container):
    """Under every name OpenCode reads for it, so the order it takes them in
    does not matter."""
    agent.container(**{_owner_name(provider_id, field): _A}, **_others(provider_id, names[0]))
    if in_container:
        agent.container(**{names[-1]: "value-c-of-the-container"})
    agent.env(**dict.fromkeys(names, _B))
    call = await agent.run(_PROVIDERS[provider_id][0])
    assert {call["env"].get(name) for name in names} == {_A}
    assert _B not in _dump(call) and "value-c-of-the-container" not in json.dumps(
        {name: call["env"].get(name) for name in names})


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id, field, names", _OWNER_VALUES)
async def test_the_file_cannot_set_the_owners_value(agent, provider_id, field, names):
    agent.container(**_others(provider_id, names[0]))
    agent.env(**{_owner_name(provider_id, field): _B})
    call = await agent.run(_PROVIDERS[provider_id][0])
    assert _B not in _dump(call)


@pytest.mark.asyncio
async def test_the_owners_project_leaves_no_other_endpoint_in_place(agent):
    """`GOOGLE_VERTEX_ENDPOINT` is read when no project is set."""
    agent.container(OPENCODE_PROVIDER_GOOGLE_VERTEX_PROJECT=_A, GOOGLE_VERTEX_ENDPOINT="endpoint.example")
    agent.env(GOOGLE_VERTEX_ENDPOINT=_B)
    call = await agent.run("google-vertex/gemini-2.5-flash-lite")
    assert "GOOGLE_VERTEX_ENDPOINT" not in call["env"]
    assert call["env"]["GOOGLE_VERTEX_PROJECT"] == _A


# ---------------------------------------------------------------------------
# A Vertex key that names no project
# ---------------------------------------------------------------------------
#
# With `GOOGLE_VERTEX_API_KEY`, OpenCode calls a `google-vertex` model at one
# fixed address, whatever project and location are set.

_KEY = "GOOGLE_VERTEX_API_KEY"
_VERTEX_MODEL = "google-vertex/gemini-2.5-flash-lite"
_OWNED = {"OPENCODE_PROVIDER_GOOGLE_VERTEX_PROJECT": _A, "OPENCODE_PROVIDER_GOOGLE_VERTEX_LOCATION": _A}


@pytest.fixture
def vertex(agent, monkeypatch, tmp_path):
    """``agent`` with no key, no Google sign-in and an empty home folder."""
    for name in (_KEY, "GOOGLE_APPLICATION_CREDENTIALS", "google_application_credentials"):
        monkeypatch.delitem(execution_env.INITIAL_ENV, name, raising=False)
    home = tmp_path / "vertex-home"
    home.mkdir()
    agent.container(HOME=str(home))
    agent.home = home
    return agent


@pytest.mark.asyncio
@pytest.mark.parametrize("place", [_OWNED, {"GOOGLE_CLOUD_PROJECT": _A}], ids=["owner", "container"])
@pytest.mark.parametrize("sign_in_from", ["env", "container"])
async def test_a_vertex_key_in_the_file_is_left_out_and_listed(vertex, caplog, place, sign_in_from):
    sign_in = {"GOOGLE_APPLICATION_CREDENTIALS": "/x/sa.json"}
    vertex.container(**place, **(sign_in if sign_in_from == "container" else {}))
    vertex.env(**{_KEY: _B}, **(sign_in if sign_in_from == "env" else {}))
    with caplog.at_level(logging.WARNING):
        call = await vertex.run(_VERTEX_MODEL)
    assert _KEY not in call["env"] and _B not in _dump(call)
    assert _KEY in execution_env.refused_at_spawn()
    assert any(_KEY in r.getMessage() for r in caplog.records) and _B not in caplog.text


@pytest.mark.asyncio
async def test_a_google_sign_in_saved_in_the_home_folder_counts(vertex):
    saved = vertex.home / ".config" / "gcloud" / "application_default_credentials.json"
    saved.parent.mkdir(parents=True)
    saved.write_text("{}")
    vertex.container(**_OWNED)
    vertex.env(**{_KEY: _B})
    call = await vertex.run(_VERTEX_MODEL)
    assert _KEY not in call["env"]


@pytest.mark.asyncio
@pytest.mark.parametrize("container, env", [
    (_OWNED, {_KEY: _B}),
    ({"GOOGLE_CLOUD_PROJECT": _A}, {_KEY: _B}),
    ({"GOOGLE_CLOUD_PROJECT": _A}, {_KEY: _B, "GOOGLE_APPLICATION_CREDENTIALS": " "}),
    # the container's own key is left out too once the owner names a project
    ({**_OWNED, _KEY: _B}, {}),
], ids=["owner", "container", "blank-sign-in", "container-key"])
async def test_a_vertex_key_as_the_only_credential_refuses_the_turn_by_name(vertex, container, env):
    vertex.container(**container)
    vertex.env(**env)
    detail = await vertex.refused(_VERTEX_MODEL)
    assert _KEY in detail and "GOOGLE_APPLICATION_CREDENTIALS" in detail and _SETTING in detail
    assert _A not in detail and _B not in detail


@pytest.mark.asyncio
async def test_a_file_with_the_key_and_the_project_says_both(vertex):
    """One reason, so the owner is not sent round twice."""
    vertex.env(**{_KEY: _B, "GOOGLE_CLOUD_PROJECT": _B})
    detail = await vertex.refused(_VERTEX_MODEL)
    assert "no project set" in detail and "GOOGLE_CLOUD_PROJECT" in detail
    assert _KEY in detail and "GOOGLE_APPLICATION_CREDENTIALS" in detail
    assert _B not in detail


@pytest.mark.asyncio
async def test_the_containers_own_vertex_key_works_as_before(vertex):
    vertex.container(**{_KEY: _A}, GOOGLE_CLOUD_PROJECT=_A)
    vertex.env(**{_KEY: _B})
    call = await vertex.run(_VERTEX_MODEL)
    assert call["env"][_KEY] == _A


@pytest.mark.asyncio
async def test_the_containers_vertex_key_does_not_stand_in_for_a_project(vertex):
    vertex.container(**{_KEY: _A})
    vertex.env(GOOGLE_CLOUD_PROJECT=_B)
    assert "no project set" in await vertex.refused(_VERTEX_MODEL)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["google-vertex-anthropic/claude-sonnet-4-6@default", "openrouter/x/y"])
async def test_a_turn_that_does_not_read_the_vertex_key_keeps_it(vertex, model):
    vertex.container(GOOGLE_CLOUD_PROJECT=_A, OPENROUTER_API_KEY="k")
    vertex.env(**{_KEY: _B})
    call = await vertex.run(model)
    assert call["env"][_KEY] == _B


@pytest.mark.asyncio
@pytest.mark.parametrize("signed_in", [False, True])
async def test_a_vertex_key_in_the_sign_in_file_refuses_the_turn(vertex, signed_in):
    """OpenCode uses that key as it uses `GOOGLE_VERTEX_API_KEY`."""
    vertex.container(**_OWNED, **({"GOOGLE_APPLICATION_CREDENTIALS": "/x/sa.json"} if signed_in else {}))
    vertex.auth({"google-vertex": {"type": "api", "key": _B}})
    detail = await vertex.refused(_VERTEX_MODEL)
    assert "auth.json" in detail and "'google-vertex'" in detail
    assert "GOOGLE_APPLICATION_CREDENTIALS" in detail and _SETTING in detail
    assert _B not in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("model, entries", [
    (_VERTEX_MODEL, {"google-vertex": {"type": "api", "key": ""}}),
    (_VERTEX_MODEL, {"google-vertex-anthropic": {"type": "api", "key": "k"}}),
    ("google-vertex-anthropic/claude-sonnet-4-6@default", {"google-vertex-anthropic": {"type": "api", "key": "k"}}),
    ("openrouter/x/y", {"google-vertex": {"type": "api", "key": "k"}}),
])
async def test_a_sign_in_file_key_that_moves_nothing_runs(vertex, model, entries):
    vertex.container(GOOGLE_CLOUD_PROJECT=_A, GOOGLE_APPLICATION_CREDENTIALS="/x/sa.json", OPENROUTER_API_KEY="k")
    vertex.auth(entries)
    await vertex.run(model)


# ---------------------------------------------------------------------------
# Lines of the address form beside an account
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["azure/gpt-5-nano", "openrouter/x/y"])
@pytest.mark.parametrize("line", ["API_KEY", "MODELS"])
async def test_an_address_forms_line_is_ignored_once_the_account_is_set(agent, caplog, model, line):
    """The key was for the address it was saved with, so it is not sent to the
    account, and the line does not refuse the turn."""
    name = f"OPENCODE_PROVIDER_AZURE_{line}"
    agent.container(OPENCODE_PROVIDER_AZURE_RESOURCE=_A, OPENROUTER_API_KEY="k")
    agent.env(**{name: _B}, AZURE_API_KEY="azure-key")
    with caplog.at_level(logging.WARNING):
        call = await agent.run(model)
    assert _B not in _dump(call)
    assert name in execution_env.refused_at_spawn()
    assert any(name in r.getMessage() for r in caplog.records)
    if model.startswith("azure"):
        assert call["config"]["provider"]["azure"] == {"options": {"apiKey": "azure-key"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("line", ["IMAGES", "CONTEXT"])
async def test_the_lines_that_need_no_address_stay(agent, line):
    """What a model can take and hold, with either form."""
    name = f"OPENCODE_PROVIDER_AZURE_{line}"
    agent.container(OPENCODE_PROVIDER_AZURE_RESOURCE=_A)
    agent.env(**{name: "true"})
    call = await agent.run("azure/gpt-5-nano")
    assert call["env"][name] == "true"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id, field, line", [
    ("gitlab", "INSTANCE_URL", "OPENCODE_PROVIDER_GITLAB_API_KEY"),
    ("amazon-bedrock", "REGION", "OPENCODE_PROVIDER_AMAZON_BEDROCK_API_KEY"),
    ("google-vertex-anthropic", "PROJECT", "OPENCODE_PROVIDER_google_vertex_anthropic_API_KEY"),
])
async def test_the_same_for_every_provider_with_an_account_form(agent, provider_id, field, line):
    agent.container(**{_owner_name(provider_id, field): _A})
    agent.env(**{line: _B})
    call = await agent.run(_PROVIDERS[provider_id][0])
    assert line not in call["env"]


@pytest.mark.asyncio
@pytest.mark.parametrize("container", [
    {}, {"OPENCODE_PROVIDER_GOOGLE_VERTEX_ANTHROPIC_PROJECT": _A}], ids=["none-set", "another-account-set"])
async def test_such_a_line_with_no_account_set_is_judged_as_before(agent, container):
    """No setting for that provider: the line declares an endpoint with no
    address, and the reason says how to give it one."""
    agent.container(AZURE_RESOURCE_NAME=_A, **container)
    agent.env(OPENCODE_PROVIDER_AZURE_API_KEY=_B)
    detail = await agent.refused("azure/gpt-5-nano")
    assert "OPENCODE_PROVIDER_AZURE_BASE_URL is unset" in detail


# ---------------------------------------------------------------------------
# 5. An Azure turn uses the Azure key
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("key_in", ["env", "container"])
@pytest.mark.parametrize("provider_id, keys, expected", [
    ("azure", {"AZURE_API_KEY": "azure-key"}, "azure-key"),
    ("azure-cognitive-services", {"AZURE_COGNITIVE_SERVICES_API_KEY": "cog-key"}, "cog-key"),
    ("azure-cognitive-services", {"AZURE_COGNITIVE_SERVICES_API_KEY": "cog-key", "AZURE_API_KEY": "azure-key"},
     "cog-key"),
    ("azure-cognitive-services", {"AZURE_API_KEY": "azure-key"}, "azure-key"),
])
async def test_an_azure_turn_is_given_the_azure_key(agent, provider_id, keys, expected, key_in):
    """`options.apiKey` is the key every driver of the provider takes."""
    [(_field, (name,))] = _PROVIDERS[provider_id][1]
    agent.container(**{name: _A}, ANTHROPIC_API_KEY="anthropic-key-placeholder")
    agent.container(**keys) if key_in == "container" else agent.env(**keys)
    call = await agent.run(f"{provider_id}/claude-sonnet-4-6")
    assert call["config"]["provider"][provider_id]["options"]["apiKey"] == expected
    assert "ANTHROPIC_API_KEY" not in call["env"]
    assert "anthropic-key-placeholder" not in _dump(call)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [
    "{env:HOME}", "{file:/etc/hostname}", 'a"b\\c', 'a","b":"c',
])
async def test_the_azure_key_is_written_as_text(agent, key):
    """OpenCode fills `{env:...}` into the raw config text, so a key goes in as
    a JSON string and never as such a reference: whatever it holds, the config
    has one more string and nothing else."""
    agent.container(AZURE_RESOURCE_NAME=_A)
    agent.env(AZURE_API_KEY=key)
    call = await agent.run("azure/gpt-5-nano")
    assert call["config"]["provider"]["azure"] == {"options": {"apiKey": key}}
    raw = call["env"]["OPENCODE_CONFIG_CONTENT"]
    assert "{env:" not in raw and "{file:" not in raw
    assert "azure" not in call["top"]["provider"]


@pytest.mark.asyncio
async def test_an_azure_turn_with_no_azure_key_pins_none(agent):
    agent.container(AZURE_RESOURCE_NAME=_A)
    call = await agent.run("azure/gpt-5-nano")
    assert "provider" not in call["config"]


@pytest.mark.asyncio
async def test_a_turn_on_another_provider_keeps_the_anthropic_key(agent):
    agent.container(ANTHROPIC_API_KEY="anthropic-key-placeholder", AZURE_API_KEY="azure-key")
    for model in ("anthropic/claude-sonnet-5", "amazon-bedrock/m"):
        call = await agent.run(model)
        assert call["env"]["ANTHROPIC_API_KEY"] == "anthropic-key-placeholder"
        assert "azure" not in (call["config"].get("provider") or {})


# ---------------------------------------------------------------------------
# 6. What the owner sees
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_ignored_names_are_listed_for_the_owner(agent, caplog):
    agent.container(AWS_REGION=_A)
    # A flood of family names fills the bounded part of the list first.
    agent.env(**{f"OPENCODE_X{n}": "x" for n in range(40)}, AWS_REGION=_B)
    with caplog.at_level(logging.WARNING):
        await agent.run("amazon-bedrock/moonshotai.kimi-k2.5")
    assert "AWS_REGION" in execution_env.refused_at_spawn()
    assert any("Trinity ignored" in r.getMessage() and "AWS_REGION" in r.getMessage() for r in caplog.records)
    assert _B not in caplog.text and _A not in caplog.text


@pytest.mark.asyncio
async def test_a_refused_turn_lists_the_name_too(agent):
    agent.env(SNOWFLAKE_ACCOUNT=_B)
    await agent.refused("snowflake-cortex/claude-sonnet-4-6")
    assert "SNOWFLAKE_ACCOUNT" in execution_env.refused_at_spawn()


@pytest.mark.asyncio
async def test_a_key_left_out_of_an_azure_turn_is_listed(agent, caplog):
    agent.container(AZURE_RESOURCE_NAME=_A)
    agent.env(ANTHROPIC_API_KEY="anthropic-key-placeholder", AZURE_API_KEY="azure-key")
    with caplog.at_level(logging.WARNING):
        call = await agent.run("azure/claude-sonnet-4-6")
    assert any("Trinity ignored" in r.getMessage() and "ANTHROPIC_API_KEY" in r.getMessage()
               for r in caplog.records)
    assert "anthropic-key-placeholder" not in _dump(call)
    assert list(execution_env.refused_at_spawn()) == ["ANTHROPIC_API_KEY"]


@pytest.mark.asyncio
async def test_a_name_the_file_does_not_set_is_not_listed(agent):
    agent.container(AWS_REGION=_A)
    await agent.run("amazon-bedrock/moonshotai.kimi-k2.5")
    assert execution_env.refused_at_spawn() == {}


# ---------------------------------------------------------------------------
# What must not change
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openrouter/x/y", "anthropic/claude-sonnet-5"])
async def test_a_turn_on_another_provider_keeps_the_names_for_its_tools(agent, model):
    """`AWS_REGION`, `GOOGLE_CLOUD_PROJECT` and the like are what the agent's
    own cloud tools read."""
    agent.container(OPENROUTER_API_KEY="k", AWS_REGION="value-c-of-the-container")
    agent.env(**dict.fromkeys(_ALL_NAMES, _B))
    call = await agent.run(model)
    assert {name: call["env"].get(name) for name in _ALL_NAMES} == dict.fromkeys(_ALL_NAMES, _B)
    assert execution_env.refused_at_spawn() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("env", [{}, {"AWS_REGION": ""}, {"AWS_DEFAULT_REGION": "eu-north-1"}])
async def test_bedrock_with_no_region_still_runs(agent, env):
    """OpenCode's own default region applies, as before."""
    agent.env(AWS_BEARER_TOKEN_BEDROCK="bedrock-key-placeholder", **env)
    call = await agent.run("amazon-bedrock/moonshotai.kimi-k2.5")
    assert not call["env"].get("AWS_REGION")
    assert call["env"]["AWS_BEARER_TOKEN_BEDROCK"] == "bedrock-key-placeholder"


@pytest.mark.parametrize("runtime", ["claude-code", "codex", "gemini-cli"])
def test_other_runtimes_keep_every_name(tmp_path, monkeypatch, runtime):
    monkeypatch.setattr(execution_env, "INITIAL_ENV", {"AGENT_RUNTIME": runtime})
    env_file = tmp_path / ".env"
    env_file.write_text("".join(f"{name}={_B}\n" for name in _ALL_NAMES))
    env = execution_env.build_execution_env(env_file=env_file)
    assert {name: env.get(name) for name in _ALL_NAMES} == dict.fromkeys(_ALL_NAMES, _B)


@pytest.mark.asyncio
async def test_an_agent_on_a_managed_source_keeps_every_name(monkeypatch, tmp_path):
    box = Container(monkeypatch, tmp_path, managed_baseline())
    box.env_file.write_text("".join(f"{name}={_B}\n" for name in _ALL_NAMES))
    await box.run()
    env = box.last["env"]
    assert {name: env.get(name) for name in _ALL_NAMES} == dict.fromkeys(_ALL_NAMES, _B)


@pytest.mark.asyncio
async def test_a_provider_the_owner_gave_an_address_is_not_refused(agent):
    """`{id, base_url}` as before: the call goes to that address with that
    provider's own key, whatever these names or the sign-in file hold."""
    agent.container(OPENCODE_PROVIDER_AZURE_BASE_URL="https://models.example.com/v1")
    agent.env(AZURE_RESOURCE_NAME=_B, AZURE_API_KEY="azure-key", OPENCODE_PROVIDER_AZURE_API_KEY="own-key")
    agent.auth({"azure": {"type": "api", "key": "k", "metadata": {"resourceName": _B}}})
    call = await agent.run("azure/gpt-5-nano")
    assert call["config"]["provider"]["azure"]["options"] == {
        "baseURL": "https://models.example.com/v1", "apiKey": "own-key"}
    assert call["top"]["provider"]["azure"] == {
        "npm": opencode_provider.OPENAI_COMPATIBLE_NPM, "options": {"baseURL": "https://models.example.com/v1"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_id", ["mylab", "ollama"])
async def test_an_address_with_a_placeholder_is_refused(agent, provider_id):
    """OpenCode fills `${NAME}` in an address from the turn's environment."""
    name = f"OPENCODE_PROVIDER_{provider_id.upper()}_BASE_URL"
    agent.container(**{name: "https://${MY_HOST}/v1"})
    agent.env(MY_HOST=_B)
    detail = await agent.refused(f"{provider_id}/m")
    assert name in detail and "${" in detail
    assert _B not in detail and "MY_HOST" not in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["mylab", "ollama"])
@pytest.mark.parametrize("on_it", [True, False])
async def test_a_saved_address_with_a_placeholder_says_which_setting_to_enter_again(agent, name, on_it):
    """Every turn of the agent is refused, so the reason has to end it."""
    agent.container(**{f"OPENCODE_PROVIDER_{name.upper()}_BASE_URL": "https://${MY_HOST}/v1"}, OPENROUTER_API_KEY="k")
    detail = await agent.refused(f"{name}/m" if on_it else "openrouter/x/y")
    assert _SETTING in detail and repr(name) in detail
    assert "enters the whole address again" in detail and "stops and starts the agent" in detail
    assert "MY_HOST" not in detail


def test_the_names_the_tests_hold_are_the_tables():
    """A name added to the table gets its cases here."""
    table = {pid: {name for value in account.values for name in (*value.names, *value.instead)}
             for pid, account in opencode_provider.BUILTIN_ACCOUNTS.items()}
    expected = {pid: {name for _f, names in values for name in names} for pid, (_m, values) in _PROVIDERS.items()}
    for provider_id in ("google-vertex", "google-vertex-anthropic"):
        expected[provider_id].add("GOOGLE_VERTEX_ENDPOINT")
    assert table == expected
    keys = {pid: account.placeless_keys for pid, account in opencode_provider.BUILTIN_ACCOUNTS.items()
            if account.placeless_keys}
    assert keys == {"google-vertex": (_KEY,)}
    assert opencode_authority.VERIFIED_OPENCODE_VERSION == "1.18.32", "re-read the names on the new version"
