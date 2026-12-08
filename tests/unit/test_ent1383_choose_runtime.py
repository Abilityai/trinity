"""A new agent's runtime can be chosen, and has an instance default
(abilityai/trinity-enterprise#1383).

Before this a runtime was reachable only from a template's `runtime:` block.
The request model defaulted the field to Claude Code, so the server could not
tell "nobody chose" from "chose Claude Code", no setting named an instance
default, and an OpenCode agent with no provider behind it was created and then
failed its first turn.

Precedence: the template's own block, then the request, then the instance
default, then Claude Code. OpenCode chosen by the request or the default is
refused when the platform has no provider for it, and is never created on
another runtime.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).resolve().parents[2]
_BACKEND_STR = str(_REPO / "src" / "backend")
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)

from db_harness import db_backend  # noqa: E402,F401

pytestmark = pytest.mark.unit

ANTHROPIC_KEY = "sk-ant-api-not-a-real-key"
OPENROUTER_KEY = "sk-or-v1-not-a-real-key"


class _Settings:
    """The settings table, as the three modules that read it see it."""

    def __init__(self):
        self.rows = {}
        self.subscription = False

    def get_setting_value(self, key, default=None):
        return self.rows.get(key, default)

    def set_setting(self, key, value):
        self.rows[key] = value

    def delete_setting(self, key):
        return self.rows.pop(key, None) is not None

    def has_any_subscription(self):
        return self.subscription


@pytest.fixture
def instance(monkeypatch):
    """An instance with no key of any kind and no setting written."""
    pytest.importorskip("docker", reason="backend venv required")
    import services.settings_service as ss
    from routers.settings import provider_keys
    from services import runtime_catalog

    store = _Settings()
    keys = {"anthropic": "", "openrouter": "", "gemini": ""}
    monkeypatch.setattr(runtime_catalog, "db", store)
    monkeypatch.setattr(ss, "db", store)
    monkeypatch.setattr(provider_keys, "db", store)
    monkeypatch.setattr(runtime_catalog, "get_anthropic_api_key", lambda: keys["anthropic"])
    monkeypatch.setattr(runtime_catalog, "get_gemini_api_key", lambda: keys["gemini"])
    monkeypatch.setattr(ss.settings_service, "get_openrouter_api_key", lambda: keys["openrouter"])
    store.keys = keys
    return store


def _catalog():
    from services import runtime_catalog

    return runtime_catalog


def _crud():
    from services.agent_service import crud

    return crud


def _config(**kw):
    from models import AgentConfig

    return AgentConfig(name="agent-1", **kw)


def _user(role="admin"):
    from models import User

    return User(id=1, username="owner", role=role)


def _row(runtime_id):
    return next(r for r in _catalog().list_runtimes() if r["id"] == runtime_id)


# ---------------------------------------------------------------------------
# The instance default
# ---------------------------------------------------------------------------

def test_the_default_is_claude_code_until_an_admin_changes_it(instance):
    assert _catalog().get_default_runtime() == "claude-code"
    assert _catalog().set_default_runtime("opencode") == "opencode"
    assert _catalog().get_default_runtime() == "opencode"


@pytest.mark.parametrize("stored", ["", "   ", "gpt", "open code", "../etc", "OPENCODE2"])
def test_a_stored_default_this_build_does_not_know_reads_as_claude_code(instance, stored):
    """The generic settings route can write any text into the row."""
    instance.rows["default_agent_runtime"] = stored
    assert _catalog().get_default_runtime() == "claude-code"


@pytest.mark.parametrize("spelling,runtime", [
    ("OpenCode", "opencode"), (" codex ", "codex"), ("gemini", "gemini-cli"), ("claude", "claude-code"),
])
def test_other_spellings_of_a_runtime_store_one_id(instance, spelling, runtime):
    assert _catalog().set_default_runtime(spelling) == runtime
    assert instance.rows["default_agent_runtime"] == runtime


def test_an_unknown_default_is_refused_and_nothing_is_stored(instance):
    with pytest.raises(ValueError, match="Unknown runtime"):
        _catalog().set_default_runtime("gpt")
    assert "default_agent_runtime" not in instance.rows


# ---------------------------------------------------------------------------
# What each runtime needs, and whether this instance has it
# ---------------------------------------------------------------------------

def test_every_runtime_is_listed_with_what_it_needs(instance):
    rows = _catalog().list_runtimes()
    assert [r["id"] for r in rows] == ["claude-code", "opencode", "codex", "gemini-cli"]
    assert all(r["needs"] and r["label"] for r in rows)
    assert [r["id"] for r in rows if r["is_default"]] == ["claude-code"]
    assert [r["id"] for r in rows if r["refused_when_unavailable"]] == ["opencode"]


def test_opencode_with_nothing_behind_it_says_what_is_missing_and_where(instance):
    row = _row("opencode")
    assert row["available"] is False
    assert row["model"] == "anthropic/claude-sonnet-5"
    assert "Anthropic API key" in row["reason"]
    assert "Settings" in row["fix"]


def test_opencode_is_judged_by_the_provider_of_the_model_it_would_run(instance):
    instance.keys["anthropic"] = ANTHROPIC_KEY
    assert _row("opencode")["available"] is True

    instance.rows["platform_default_model_opencode"] = "openrouter/anthropic/claude-sonnet-5"
    row = _row("opencode")
    assert row["available"] is False and "OpenRouter key" in row["reason"]

    instance.keys["openrouter"] = OPENROUTER_KEY
    assert _row("opencode")["available"] is True


@pytest.mark.parametrize("model", ["ollama/qwen3.6:27b", "openai/gpt-5", "myhost/some-model"])
def test_a_provider_the_platform_does_not_supply_is_not_refused(instance, model):
    """Ollama has an address to fall back to, and any other provider's key
    lives in the agent's own credentials."""
    instance.rows["platform_default_model_opencode"] = model
    assert _row("opencode")["available"] is True
    _catalog().require_ready("opencode")


def test_the_other_runtimes_report_what_is_missing(instance):
    assert _row("claude-code")["available"] is False
    assert _row("gemini-cli")["available"] is False
    assert _row("codex")["available"] is True

    instance.subscription = True
    assert _row("claude-code")["available"] is True
    instance.keys["gemini"] = "AIza-not-a-real-key"
    assert _row("gemini-cli")["available"] is True


def test_the_list_carries_no_key(instance):
    instance.keys.update(anthropic=ANTHROPIC_KEY, openrouter=OPENROUTER_KEY, gemini="AIza-not-a-real-key")
    text = json.dumps(_catalog().list_runtimes())
    for key in instance.keys.values():
        assert key not in text and key[:10] not in text


# ---------------------------------------------------------------------------
# The create path
# ---------------------------------------------------------------------------

def _checked(config):
    _crud()._check_runtime(config)
    return config


def _local_template(monkeypatch, tmp_path, template, **config_kw):
    crud = _crud()
    template_dir = tmp_path / "demo"
    template_dir.mkdir(exist_ok=True)
    (template_dir / "template.yaml").write_text(yaml.safe_dump(template))
    monkeypatch.setattr(crud, "_resolve_local_template_dir", lambda name: template_dir)
    config = _config(template="local:demo", **config_kw)
    asyncio.run(crud._resolve_template(config, _user("creator")))
    return config


def test_a_request_that_names_no_runtime_carries_none():
    """Unset is how the server tells "nobody chose" from "chose Claude Code"."""
    assert _config().runtime is None
    assert _config(runtime="claude-code").runtime == "claude-code"


def test_nobody_chose_and_no_default_is_set_so_it_is_claude_code(instance):
    assert _checked(_config()).runtime == "claude-code"


def test_nobody_chose_so_the_instance_default_decides(instance):
    instance.keys["anthropic"] = ANTHROPIC_KEY
    _catalog().set_default_runtime("opencode")
    assert _checked(_config()).runtime == "opencode"


def test_the_request_wins_over_the_instance_default(instance):
    instance.keys["anthropic"] = ANTHROPIC_KEY
    _catalog().set_default_runtime("opencode")
    assert _checked(_config(runtime="codex")).runtime == "codex"
    assert _checked(_config(runtime="claude-code")).runtime == "claude-code"


def test_the_template_wins_over_the_instance_default_and_the_request(
    db_backend, instance, monkeypatch, tmp_path,  # noqa: F811
):
    instance.keys["anthropic"] = ANTHROPIC_KEY
    _catalog().set_default_runtime("opencode")
    config = _local_template(monkeypatch, tmp_path, {"runtime": {"type": "codex"}}, runtime="gemini-cli")
    assert _checked(config).runtime == "codex"


def test_a_template_that_declares_no_runtime_gets_the_instance_default(
    db_backend, instance, monkeypatch, tmp_path,  # noqa: F811
):
    instance.keys["anthropic"] = ANTHROPIC_KEY
    _catalog().set_default_runtime("opencode")
    config = _local_template(monkeypatch, tmp_path, {"name": "demo"})
    assert _checked(config).runtime == "opencode"


def _refusal(config):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as caught:
        _checked(config)
    return caught.value


def test_opencode_by_request_with_no_provider_is_refused_by_name(instance):
    config = _config(runtime="opencode")
    refusal = _refusal(config)
    assert refusal.status_code == 400
    assert refusal.detail["code"] == "runtime_not_configured"
    assert refusal.detail["runtime"] == "opencode"
    assert "Settings" in refusal.detail["fix"]
    assert "Nothing was created" in refusal.detail["message"]
    # The create dialog renders a structured refusal's `error`.
    assert refusal.detail["error"] == refusal.detail["message"]
    # Refused, and not turned into a Claude Code agent on the way.
    assert config.runtime == "opencode"


def test_opencode_by_instance_default_with_no_provider_is_refused(instance):
    _catalog().set_default_runtime("opencode")
    config = _config()
    assert _refusal(config).detail["code"] == "runtime_not_configured"
    assert config.runtime == "opencode"


def test_the_refusal_follows_the_model_the_request_names(instance):
    instance.keys["anthropic"] = ANTHROPIC_KEY
    refusal = _refusal(_config(runtime="opencode", runtime_model="openrouter/meta/llama-4"))
    assert "OpenRouter key" in refusal.detail["message"]
    assert _checked(_config(runtime="opencode", runtime_model="anthropic/claude-sonnet-5")).runtime == "opencode"


def test_a_template_that_declares_opencode_itself_is_created_as_before(
    db_backend, instance, monkeypatch, tmp_path,  # noqa: F811
):
    """It brings its own credentials; the platform's provider is not asked for."""
    config = _local_template(
        monkeypatch, tmp_path, {"runtime": {"type": "opencode", "model": "openrouter/meta/llama-4"}},
    )
    assert _checked(config).runtime == "opencode"


def test_a_request_cannot_claim_its_runtime_came_from_a_template(instance):
    from models import AgentConfig

    config = AgentConfig(**{"name": "agent-1", "runtime": "opencode", "_runtime_from_template": True})
    assert config._runtime_from_template is False
    assert _refusal(config).detail["code"] == "runtime_not_configured"


def test_a_github_create_is_refused_before_anything_is_reserved(db_backend, instance, monkeypatch):  # noqa: F811
    from fastapi import HTTPException

    crud = _crud()
    reserved = []

    async def _passthrough_fork(config, user, gh, repo, pat, tier, branch, **_):
        return repo, pat, tier, None

    async def _ok(*a, **k):
        return None

    async def _reserve(*a, **k):
        reserved.append(a)
        return None, None

    monkeypatch.setattr(
        crud, "_resolve_github_repo_and_pat", lambda *a, **k: (None, "owner/repo", "pat", "per_user"),
    )
    monkeypatch.setattr(crud, "_apply_fork_to_own", _passthrough_fork)
    monkeypatch.setattr(crud, "_validate_github_access", _ok)
    monkeypatch.setattr(crud, "_reserve_git_instance", _reserve)
    monkeypatch.setattr(
        crud, "fetch_template_metadata_result_for_create", lambda repo, pat=None, ref=None: ({}, None),
    )
    config = _config(template="github:owner/repo", runtime="opencode")
    with pytest.raises(HTTPException) as caught:
        asyncio.run(crud._resolve_template(config, _user("creator")))
    assert caught.value.detail["code"] == "runtime_not_configured"
    assert reserved == []


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------

class _Request:
    client = None
    scope = {"path": "/api/settings/test"}

    class state:  # noqa: N801
        request_id = None


@pytest.fixture
def audited(monkeypatch):
    # Through the modules that call it: the unit conftest re-imports the audit
    # service between tests, so a fresh import here is not the routes' object.
    pytest.importorskip("docker", reason="backend venv required")
    from routers.settings import agent_defaults, provider_keys

    seen = []

    async def _log(**kw):
        seen.append(kw)

    for module in (agent_defaults, provider_keys):
        monkeypatch.setattr(module.platform_audit_service, "log", _log)
    return seen


def test_an_admin_sets_the_default_runtime_and_it_is_audited(instance, audited):
    from models import DefaultAgentRuntimeUpdate
    from routers.settings import agent_defaults

    before = asyncio.run(agent_defaults.get_default_agent_runtime(current_user=_user()))
    assert before["runtime"] == "claude-code" and before["fallback"] == "claude-code"

    instance.keys["anthropic"] = ANTHROPIC_KEY
    out = asyncio.run(agent_defaults.update_default_agent_runtime(
        DefaultAgentRuntimeUpdate(runtime="opencode"), _Request(), current_user=_user(),
    ))
    assert out["runtime"] == "opencode"
    assert asyncio.run(agent_defaults.get_default_agent_runtime(current_user=_user()))["runtime"] == "opencode"
    assert audited[-1]["details"] == {"setting": "default_agent_runtime", "action": "update", "value": "opencode"}


def test_the_default_runtime_routes_are_admin_only_and_refuse_an_unknown_runtime(instance, audited):
    from fastapi import HTTPException
    from models import DefaultAgentRuntimeUpdate
    from routers.settings import agent_defaults

    for call in (
        lambda: agent_defaults.get_default_agent_runtime(current_user=_user("creator")),
        lambda: agent_defaults.update_default_agent_runtime(
            DefaultAgentRuntimeUpdate(runtime="opencode"), _Request(), current_user=_user("creator")),
    ):
        with pytest.raises(HTTPException) as caught:
            asyncio.run(call())
        assert caught.value.status_code == 403

    with pytest.raises(HTTPException) as caught:
        asyncio.run(agent_defaults.update_default_agent_runtime(
            DefaultAgentRuntimeUpdate(runtime="gpt"), _Request(), current_user=_user()))
    assert caught.value.status_code == 400
    assert instance.rows == {} and audited == []


def test_the_runtime_list_route_is_for_any_signed_in_person(instance):
    from routers import agents

    out = asyncio.run(agents.list_agent_runtimes(current_user=_user("user")))
    assert out["default"] == "claude-code"
    assert [r["id"] for r in out["runtimes"]] == ["claude-code", "opencode", "codex", "gemini-cli"]


def test_the_runtime_list_route_is_registered_before_the_agent_name_route():
    """Declared after `/{agent_name}` it would answer "agent 'runtimes' not found"."""
    pytest.importorskip("docker", reason="backend venv required")
    from routers import agents

    paths = [r.path for r in agents.router.routes if "GET" in getattr(r, "methods", ())]
    assert paths.index("/api/agents/runtimes") < paths.index("/api/agents/{agent_name}")


def test_an_admin_sets_and_clears_the_opencode_default_model(instance, audited):
    from fastapi import HTTPException
    from models import OpenCodeDefaultModelUpdate
    from routers.settings import provider_keys

    put = lambda model, role="admin": asyncio.run(provider_keys.update_opencode_default_model(  # noqa: E731
        OpenCodeDefaultModelUpdate(model=model), _Request(), current_user=_user(role)))

    assert put(" ollama/qwen3.6:27b ")["default_model"] == "ollama/qwen3.6:27b"
    assert instance.rows["platform_default_model_opencode"] == "ollama/qwen3.6:27b"

    for bad in ("claude-sonnet-5", "/model", "bad provider/model"):
        with pytest.raises(HTTPException) as caught:
            put(bad)
        assert caught.value.status_code == 400
    assert instance.rows["platform_default_model_opencode"] == "ollama/qwen3.6:27b"

    with pytest.raises(HTTPException) as caught:
        put("ollama/x", role="creator")
    assert caught.value.status_code == 403

    assert put("")["default_model"] is None
    assert "platform_default_model_opencode" not in instance.rows
    assert [e["details"]["action"] for e in audited] == ["update", "delete"]


def test_the_provider_status_says_whether_opencode_would_work_and_shows_no_key(instance):
    from routers.settings import provider_keys

    read = lambda: asyncio.run(provider_keys.get_opencode_provider_settings(current_user=_user()))  # noqa: E731
    status = read()
    assert status["ready"] is False and status["effective_model"] == "anthropic/claude-sonnet-5"
    assert status["default_model"] is None and "Anthropic API key" in status["reason"]

    instance.keys["openrouter"] = OPENROUTER_KEY
    instance.rows["platform_default_model_opencode"] = "openrouter/meta/llama-4"
    status = read()
    assert status["ready"] is True and status["reason"] is None
    assert OPENROUTER_KEY not in json.dumps(status)


# ---------------------------------------------------------------------------
# "Is it working": the OpenRouter key check
# ---------------------------------------------------------------------------

def _openrouter_answers(monkeypatch, status=None, raises=None):
    from services import platform_keys_service

    calls = []

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None, **_):
            calls.append((url, headers))
            if raises:
                raise raises
            return type("R", (), {"status_code": status})()

    monkeypatch.setattr(platform_keys_service.httpx, "AsyncClient", _Client)
    return calls


@pytest.mark.parametrize("status,valid", [(200, True), (429, True), (401, False), (403, False), (500, False)])
def test_a_key_is_judged_by_what_openrouter_says_about_the_key_itself(monkeypatch, status, valid):
    from services import platform_keys_service

    calls = _openrouter_answers(monkeypatch, status=status)
    out = asyncio.run(platform_keys_service.check_openrouter_key(OPENROUTER_KEY))
    assert out["valid"] is valid
    assert ("error" in out) is (not valid)
    # The model list answers without a key, so it could not tell a wrong one.
    assert calls == [("https://openrouter.ai/api/v1/key", {"Authorization": f"Bearer {OPENROUTER_KEY}"})]
    assert OPENROUTER_KEY not in json.dumps(out)


def test_an_unreachable_openrouter_is_not_a_bad_key(monkeypatch):
    import httpx
    from services import platform_keys_service

    _openrouter_answers(monkeypatch, raises=httpx.ConnectError("no route"))
    out = asyncio.run(platform_keys_service.check_openrouter_key(OPENROUTER_KEY))
    assert out["valid"] is False and "reach OpenRouter" in out["error"]


def test_the_check_route_tests_the_stored_key_when_none_is_pasted(instance, monkeypatch):
    from models import ApiKeyTest
    from routers.settings import provider_keys

    calls = _openrouter_answers(monkeypatch, status=200)
    check = lambda key, role="admin": asyncio.run(provider_keys.test_openrouter_key(  # noqa: E731
        ApiKeyTest(api_key=key), _Request(), current_user=_user(role)))

    assert check("")["valid"] is False and calls == []  # nothing stored, nothing asked

    instance.keys["openrouter"] = OPENROUTER_KEY
    assert check("")["valid"] is True
    assert calls[-1][1] == {"Authorization": f"Bearer {OPENROUTER_KEY}"}

    assert check("sk-or-v1-pasted")["valid"] is True
    assert calls[-1][1] == {"Authorization": "Bearer sk-or-v1-pasted"}

    from fastapi import HTTPException
    with pytest.raises(HTTPException) as caught:
        check("", role="creator")
    assert caught.value.status_code == 403


# ---------------------------------------------------------------------------
# A system manifest member
# ---------------------------------------------------------------------------

def _manifest(member: dict):
    from services import system_service

    return system_service.parse_manifest(yaml.safe_dump({
        "name": "demo",
        "agents": {"worker": {"template": "local:scout", **member}},
    }))


@pytest.mark.parametrize("member,named", [({"runtime": "gemini"}, ["runtime"]),
                                          ({"runtime": "gemini", "runtime_model": "gemini-3-pro"},
                                           ["runtime", "runtime_model"])])
def test_a_declared_only_member_is_told_its_runtime_is_ignored(instance, member, named):
    from services import system_service

    warnings = system_service.validate_manifest(_manifest({"deploy": False, **member}))
    (line,) = [w for w in warnings if "ignored key(s)" in w]
    assert all(key in line for key in named)
    assert not [w for w in system_service.validate_manifest(_manifest({"deploy": False}))
                if "ignored key(s)" in w]


def test_a_manifest_member_names_its_runtime_and_the_create_gets_it(instance):
    from services import system_service

    cfg = _manifest({"runtime": "Gemini", "runtime_model": " gemini-3-pro "}).agents["worker"]
    assert (cfg.runtime, cfg.runtime_model) == ("gemini-cli", "gemini-3-pro")
    built = system_service._member_agent_config("demo-worker", cfg, {"cpu": "2", "memory": "4g"})
    assert (built.runtime, built.runtime_model) == ("gemini-cli", "gemini-3-pro")


def test_a_manifest_member_with_no_runtime_leaves_it_to_the_default(instance):
    from services import system_service

    manifest = _manifest({})
    cfg = manifest.agents["worker"]
    assert cfg.runtime is None and cfg.runtime_model is None
    assert system_service._member_agent_config("demo-worker", cfg, {"cpu": "2", "memory": "4g"}).runtime is None
    assert not getattr(manifest, "unknown_agent_keys", None)


@pytest.mark.parametrize("member", [{"runtime": "gpt"}, {"runtime": ["opencode"]}, {"runtime_model": 5}])
def test_a_manifest_refuses_a_runtime_it_cannot_create(instance, member):
    with pytest.raises(ValueError, match="worker"):
        _manifest(member)


# ---------------------------------------------------------------------------
# Copies that must agree
# ---------------------------------------------------------------------------

def test_the_backend_names_the_same_opencode_default_model_as_the_image():
    """The backend cannot import the base image, so the value is copied."""
    pytest.importorskip("docker", reason="backend venv required")
    image = (_REPO / "docker/base-image/agent_server/services/opencode_runtime.py").read_text()
    declared = re.search(r'^DEFAULT_OPENCODE_MODEL = "([^"]+)"', image, re.M).group(1)
    assert _catalog().OPENCODE_IMAGE_DEFAULT_MODEL == declared


def test_the_mcp_tool_offers_exactly_the_runtimes_the_backend_lists():
    """`create_agent`'s `runtime` enum is typed by hand in the MCP server."""
    pytest.importorskip("docker", reason="backend venv required")
    tools = (_REPO / "src/mcp-server/src/tools/agents.ts").read_text()
    block = tools[tools.index("runtime: z\n"):]
    offered = re.findall(r'"([a-z-]+)"', re.search(r"\.enum\(\[(.*?)\]\)", block, re.S).group(1))
    assert tuple(offered) == _catalog().RUNTIME_IDS
    assert "/api/agents/runtimes" in (_REPO / "src/mcp-server/src/client.ts").read_text()
