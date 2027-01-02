"""trinity-enterprise#1914: the owner's setting for the account, project, region
or instance of an OpenCode agent's built-in model provider.

The setting is the one of trinity-enterprise#1385 (`PUT
/api/agents/{name}/opencode-provider`), with the same gates, which now takes
either `{id, base_url}` as before or `{id, settings}` for a listed provider:

  1. it is saved, read back, cleared and audited like an address, and the same
     callers are refused;
  2. a provider, field or value outside the list is refused by a named 400 and
     nothing is stored;
  3. at create and recreate each value is written into the container env as
     `OPENCODE_PROVIDER_<ID>_<FIELD>`, the names of any other setting are
     removed, and a cold start recreates a container that does not match;
  4. the names are the ones the agent image reads.

The agent server side is `test_ent1914_provider_account.py`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("docker", reason="backend venv required")

for _dir in (Path(__file__).resolve().parents[1], Path(__file__).resolve().parent):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

from db_harness import db_backend  # noqa: E402,F401
from test_ent1385_owner_provider import (  # noqa: E402,F401 (`api` and `stored` are fixtures)
    _AGENT,
    _GOOD,
    _container,
    _stored,
    api,
    stored,
)

pytestmark = pytest.mark.unit

# Each listed provider: what the owner enters, and what the container gets.
_ACCOUNTS = [
    ("azure", {"resource": "my-resource"}, {"OPENCODE_PROVIDER_AZURE_RESOURCE": "my-resource"}),
    ("azure-cognitive-services", {"resource": "my-resource"},
     {"OPENCODE_PROVIDER_AZURE_COGNITIVE_SERVICES_RESOURCE": "my-resource"}),
    ("amazon-bedrock", {"region": "eu-central-1"}, {"OPENCODE_PROVIDER_AMAZON_BEDROCK_REGION": "eu-central-1"}),
    ("google-vertex", {"project": "my-project"}, {"OPENCODE_PROVIDER_GOOGLE_VERTEX_PROJECT": "my-project"}),
    ("google-vertex-anthropic", {"project": "my-project", "location": "europe-west1"},
     {"OPENCODE_PROVIDER_GOOGLE_VERTEX_ANTHROPIC_PROJECT": "my-project",
      "OPENCODE_PROVIDER_GOOGLE_VERTEX_ANTHROPIC_LOCATION": "europe-west1"}),
    ("snowflake-cortex", {"account": "my_org-my.account"},
     {"OPENCODE_PROVIDER_SNOWFLAKE_CORTEX_ACCOUNT": "my_org-my.account"}),
    ("cloudflare-ai-gateway", {"account": "0a1b", "gateway": "my-gateway"},
     {"OPENCODE_PROVIDER_CLOUDFLARE_AI_GATEWAY_ACCOUNT": "0a1b",
      "OPENCODE_PROVIDER_CLOUDFLARE_AI_GATEWAY_GATEWAY": "my-gateway"}),
    ("gitlab", {"instance_url": "https://gitlab.example.com", "ai_gateway_url": "https://gateway.example.com"},
     {"OPENCODE_PROVIDER_GITLAB_INSTANCE_URL": "https://gitlab.example.com",
      "OPENCODE_PROVIDER_GITLAB_AI_GATEWAY_URL": "https://gateway.example.com"}),
]
_IDS = [case[0] for case in _ACCOUNTS]
_BEDROCK = {"id": "amazon-bedrock", "settings": {"region": "eu-central-1"}}


# ---------------------------------------------------------------------------
# 1. Saved, read, cleared, audited; the same callers refused
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("provider_id, settings, _env", _ACCOUNTS, ids=_IDS)
def test_the_owner_sets_reads_and_clears_an_account(api, provider_id, settings, _env):  # noqa: F811
    good = {"id": provider_id, "settings": settings}
    r = api.call("PUT", "owner_session", json=good)
    assert r.status_code == 200, r.text
    assert r.json()["provider"] == good
    # these two are about an address of the owner's own
    assert r.json()["env_name"] is None and r.json()["key_env_name"] is None
    assert json.loads(_stored()) == good
    assert api.call("GET", "owner_session").json()["provider"] == good
    assert api.call("DELETE", "owner_session").json()["provider"] is None
    assert _stored() is None
    assert [a["details"] for a in api.audited] == [{"opencode_provider": good}] * 2


@pytest.mark.parametrize("principal_id, status", [
    ("shared_user_session", 404), ("own_agent_key", 403), ("connector_key", 403), ("system_key", 403),
    ("visitor", 401),
])
def test_nobody_else_sets_an_account(api, principal_id, status):  # noqa: F811
    api.call("PUT", "owner_session", json=_BEDROCK)
    before = _stored()
    r = api.call("PUT", principal_id, json={"id": "amazon-bedrock", "settings": {"region": "us-east-1"}})
    assert r.status_code == status, r.text
    assert _stored() == before


def test_an_account_replaces_an_address_and_the_other_way_round(api):  # noqa: F811
    api.call("PUT", "owner_session", json=_GOOD)
    api.call("PUT", "owner_session", json=_BEDROCK)
    assert json.loads(_stored()) == _BEDROCK
    api.call("PUT", "owner_session", json=_GOOD)
    assert json.loads(_stored()) == _GOOD


def test_the_read_lists_the_providers_and_their_fields(api):  # noqa: F811
    """The settings page draws its form from this list."""
    listed = {p["id"]: p for p in api.call("GET", "owner_session").json()["builtin_providers"]}
    assert set(listed) == set(_IDS)
    for provider_id, settings, _env in _ACCOUNTS:
        fields = {f["name"]: f for f in listed[provider_id]["fields"]}
        assert set(settings) <= set(fields)
        assert listed[provider_id]["label"] and listed[provider_id]["credentials"]
        assert all(f["label"] and f["placeholder"] for f in fields.values())
        assert any(f["required"] for f in fields.values())
    assert [f["name"] for f in listed["google-vertex"]["fields"] if f["required"]] == ["project"]


# ---------------------------------------------------------------------------
# 2. What is refused
# ---------------------------------------------------------------------------

def _refused(api, body):  # noqa: F811
    r = api.call("PUT", "owner_session", json=body)
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "opencode_provider_refused"
    assert _stored() is None
    return detail


@pytest.mark.parametrize("value", [
    "", "  ", "a/b", "a#b", "a:b", "a b", "a?b", "a@b", "a%2fb", "${AWS_REGION}", "{env:HOME}", "..", ".a", "-a",
    "a\nb", "é", "a" * 129,
])
@pytest.mark.parametrize("provider_id, field", [
    ("azure", "resource"), ("amazon-bedrock", "region"), ("google-vertex", "project"), ("snowflake-cortex", "account"),
    ("cloudflare-ai-gateway", "gateway"),
])
def test_a_value_of_another_shape_is_refused(api, provider_id, field, value):  # noqa: F811
    extra = {"account": "0a1b"} if field == "gateway" else {}
    detail = _refused(api, {"id": provider_id, "settings": {field: value, **extra}})
    assert detail["field"] == field
    if value.strip():
        assert value not in detail["message"]


@pytest.mark.parametrize("value", [
    "", "gitlab.example.com", "ftp://gitlab.example.com", "https://u:p@gitlab.example.com",
    "https://gitlab.example.com?x=1", "https://gitlab.example.com#f", "https://${HOST}",
])
def test_a_gitlab_address_is_checked_as_an_address(api, value):  # noqa: F811
    assert _refused(api, {"id": "gitlab", "settings": {"instance_url": value}})["field"] == "instance_url"


@pytest.mark.parametrize("field, example", [
    ("instance_url", "https://gitlab.example.com"), ("ai_gateway_url", "https://gateway.example.com"),
])
@pytest.mark.parametrize("value", ["gitlab.example.com", "https://u:p@gitlab.example.com"])
def test_a_refused_address_gives_that_fields_own_example(api, field, example, value):  # noqa: F811
    settings = {"instance_url": "https://gitlab.example.com", field: value}
    message = _refused(api, {"id": "gitlab", "settings": settings})["message"]
    assert message.endswith(f"for example {example}.")


@pytest.mark.parametrize("body, field", [
    ({"id": "mylab", "settings": {"region": "x"}}, "id"),
    ({"id": "infomaniak", "settings": {"product": "x"}}, "id"),
    ({"id": "openai", "settings": {"account": "x"}}, "id"),
    ({"id": "amazon-bedrock", "settings": {}}, "region"),
    ({"id": "google-vertex", "settings": {"location": "eu"}}, "project"),
    ({"id": "cloudflare-ai-gateway", "settings": {"account": "0a1b"}}, "gateway"),
    ({"id": "amazon-bedrock", "settings": {"region": "x", "account": "y"}}, "id"),
])
def test_an_unknown_provider_or_field_or_a_missing_value_is_refused(api, body, field):  # noqa: F811
    assert _refused(api, body)["field"] == field


@pytest.mark.parametrize("body", [
    {"id": "azure"},
    {"id": "azure", "base_url": "http://192.0.2.10/v1", "settings": {"resource": "x"}},
    {"id": "azure", "settings": {"resource": 5}},
    {"id": "gitlab", "settings": {"instance_url": "https://" + "a" * 2000}},
    {"id": "azure", "settings": {"resource": "x"}, "api_key": "k-123"},
])
def test_a_body_that_is_not_one_of_the_two_shapes_is_rejected(api, body):  # noqa: F811
    assert api.call("PUT", "owner_session", json=body).status_code == 422
    assert _stored() is None


@pytest.mark.parametrize("provider_id", ["mylab", "azure"])
def test_an_address_with_a_placeholder_is_refused(api, provider_id):  # noqa: F811
    """OpenCode fills `${NAME}` in an address from the turn's environment."""
    detail = _refused(api, {"id": provider_id, "base_url": "https://${MY_HOST}/v1"})
    assert detail["field"] == "base_url"


def test_an_optional_value_left_empty_is_not_stored(api):  # noqa: F811
    r = api.call("PUT", "owner_session", json={
        "id": "google-vertex", "settings": {"project": " my-project ", "location": " "}})
    assert r.json()["provider"] == {"id": "google-vertex", "settings": {"project": "my-project"}}


# ---------------------------------------------------------------------------
# 3. How it reaches the container
# ---------------------------------------------------------------------------

_LABELS = {"trinity.agent-name": _AGENT, "trinity.agent-runtime": "opencode"}


def _written(base):
    from services.settings_service import apply_opencode_provider_env

    env = dict(base)
    apply_opencode_provider_env(env, "opencode", _AGENT)
    return env


def _matches(env):
    from services.agent_service.helpers import check_opencode_provider_env_matches

    return check_opencode_provider_env_matches(_container(env, _LABELS))


@pytest.mark.parametrize("provider_id, settings, expected", _ACCOUNTS, ids=_IDS)
def test_create_and_recreate_write_the_account(stored, provider_id, settings, expected):  # noqa: F811
    stored.set_agent_opencode_provider(_AGENT, {"id": provider_id, "settings": settings})
    stale = {
        "OPENCODE_PROVIDER_OLD_BASE_URL": "http://192.0.2.50/v1",
        **{name: "stale" for _pid, _settings, names in _ACCOUNTS for name in names},
    }
    kept = {"AGENT_RUNTIME": "opencode", "AWS_REGION": "us-west-2", "OPENCODE_PROVIDER_AZURE_API_KEY": "kept"}
    assert _written({**kept, **stale}) == {**kept, **expected}


def test_a_cold_start_recreates_a_container_that_does_not_carry_the_account(stored):  # noqa: F811
    base = {"AGENT_RUNTIME": "opencode"}
    stored.set_agent_opencode_provider(_AGENT, _BEDROCK)
    assert _matches(base) is False
    assert _matches({**base, "OPENCODE_PROVIDER_AMAZON_BEDROCK_REGION": "us-east-1"}) is False
    written = _written(base)
    assert _matches(written) is True

    stored.set_agent_opencode_provider(_AGENT, _GOOD)
    assert _matches(written) is False
    assert _matches(_written(written)) is True

    stored.set_agent_opencode_provider(_AGENT, None)
    assert _matches(written) is False
    assert _written(written) == base


def test_an_account_the_list_no_longer_has_writes_nothing(stored):  # noqa: F811
    """A stored row outlives a change of the list."""
    base = {"AGENT_RUNTIME": "opencode"}
    stored.set_agent_opencode_provider(_AGENT, {"id": "gone", "settings": {"region": "x"}})
    assert _written(base) == base and _matches(base) is True
    stored.set_agent_opencode_provider(_AGENT, {"id": "amazon-bedrock", "settings": {"gone": "x"}})
    assert _written(base) == base and _matches(base) is True


@pytest.mark.parametrize("settings", [{"region": 5}, ["eu-central-1"], None])
def test_a_stored_row_of_another_shape_reads_as_none(settings):
    from db.agent_settings.opencode_provider import _parse

    assert _parse(json.dumps({"id": "amazon-bedrock", "settings": settings})) is None


def test_a_managed_source_and_another_runtime_are_untouched(stored):  # noqa: F811
    from services import model_source_provider
    from services.settings_service import apply_opencode_provider_env

    stored.set_agent_opencode_provider(_AGENT, _BEDROCK)
    for runtime, env in (
        ("opencode", {"AGENT_RUNTIME": "opencode", model_source_provider.MARKER_ENV: "managed"}),
        ("claude-code", {"AGENT_RUNTIME": "claude-code"}),
    ):
        before = dict(env)
        apply_opencode_provider_env(env, runtime, _AGENT)
        assert env == before


# ---------------------------------------------------------------------------
# 4. One list on both sides
# ---------------------------------------------------------------------------

def test_the_providers_and_names_are_the_agent_images_own():
    """The agent image cannot import the backend, so its table is a second
    copy: the same providers, and the same variable for each field."""
    from agent_server.services import opencode_provider as image
    from services import agent_opencode_provider_service as service

    backend = {
        pid: {service.account_env_name(pid, field.name) for field in account.fields}
        for pid, account in service.ACCOUNT_PROVIDERS.items()
    }
    agent = {
        pid: {image.owner_account_env_name(pid, value.owner_field) for value in account.values if value.owner_field}
        for pid, account in image.BUILTIN_ACCOUNTS.items()
    }
    assert backend == {pid: names for pid, names in agent.items() if names}


def test_no_account_name_reads_as_a_provider_declaration():
    """`OPENCODE_PROVIDER_<ID>_<FIELD>` is also how the image reads a provider
    with an address; an account name must not declare one."""
    from agent_server.services import opencode_provider as image

    env = {name: "x" for _pid, _settings, names in _ACCOUNTS for name in names}
    assert image.provider_env(env) == {}


def test_a_failed_read_never_recreates_and_writes_nothing(stored, monkeypatch):  # noqa: F811
    from services import agent_opencode_provider_service as service

    def _boom(_name):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(service, "db", SimpleNamespace(get_agent_opencode_provider=_boom))
    assert service.container_env(_AGENT) == {}
    assert service.container_env_matches({"OPENCODE_PROVIDER_AMAZON_BEDROCK_REGION": "x"}, _AGENT) is True


def test_find_a_setting_knows_every_listed_provider():
    """The agent's Settings rail searches a list of words in the frontend, which
    cannot import this table (#5568): every provider's id and label is there,
    and no other provider's is."""
    import re

    from services import agent_opencode_provider_service as service

    source = (Path(__file__).resolve().parents[2] / "src/frontend/src/utils/agentSettings.js").read_text()
    block = re.search(r"BUILTIN_PROVIDER_NAMES = Object\.freeze\(\[(.*?)\]\)", source, re.DOTALL)
    assert block, "BUILTIN_PROVIDER_NAMES is gone from agentSettings.js"
    expected = {pid for pid in service.ACCOUNT_PROVIDERS} | {p.label.lower() for p in service.ACCOUNT_PROVIDERS.values()}
    assert set(re.findall(r"'([^']+)'", block.group(1))) == expected
