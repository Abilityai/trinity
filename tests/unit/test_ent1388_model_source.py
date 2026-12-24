"""First-run setup finishes on a model source other than Claude
(abilityai/trinity-enterprise#1388).

The real settings routers over the real settings table. The endpoint checks run
against a real HTTP server on this machine, so status codes, bodies, redirects
and refused connections are what a model server would really answer.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

pytest.importorskip("docker", reason="backend venv required")

_BACKEND = str(Path(__file__).resolve().parents[2] / "src" / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

os.environ.setdefault("CREDENTIAL_ENCRYPTION_KEY", "ab" * 32)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import routers.settings as sr  # noqa: E402
from database import db  # noqa: E402
from dependencies import get_current_user  # noqa: E402
from services import model_source_service as mss  # noqa: E402
from services import runtime_catalog  # noqa: E402
from services.secret_settings import encrypted_key_for  # noqa: E402
from services.settings_service import settings_service  # noqa: E402

pytestmark = pytest.mark.unit

KEY = "sk-or-v1-not-a-real-key"
ROUTE = "/api/settings/model-source"
_PLAIN = ("default_agent_runtime", "platform_default_model_opencode", "opencode_default_provider_base_url")
_SECRET = ("openrouter_api_key", "anthropic_api_key")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    def purge():
        for key in _PLAIN:
            db.delete_setting(key)
        for key in _SECRET:
            db.delete_setting(key)
            db.delete_setting(encrypted_key_for(key))
    for env in ("OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENCODE_DEFAULT_PROVIDER_BASE_URL"):
        monkeypatch.delenv(env, raising=False)
    claude = {"ready": False}
    monkeypatch.setattr(runtime_catalog, "claude_ready", lambda: claude["ready"])
    purge()
    yield claude
    purge()


@pytest.fixture
def client():
    return _client("admin")


def _client(role):
    app = FastAPI()
    app.include_router(sr.router)
    app.dependency_overrides[get_current_user] = lambda: types.SimpleNamespace(
        id=1, username=role, role=role, email=f"{role}@example.com",
        agent_name=None, connector_agent=None, mcp_scope=None,
    )
    return TestClient(app)


@pytest.fixture
def server():
    """A real model server. `answer` is (status, headers, body)."""
    state = types.SimpleNamespace(answer=(200, {}, b'{"data": []}'), paths=[])

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.paths.append(self.path)
            status, headers, body = state.answer
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    state.url = f"http://127.0.0.1:{httpd.server_port}"
    state.serve = lambda *ids: setattr(
        state, "answer", (200, {}, json.dumps({"data": [{"id": i} for i in ids]}).encode()))
    yield state
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def local(server, monkeypatch):
    """The server above stands in for a machine on the network."""
    async def _allowed(_root):
        return None
    monkeypatch.setattr(mss, "_refuse_unusable_host", _allowed)
    return server


@pytest.fixture
def openrouter(server, monkeypatch):
    verdict = {"valid": True}

    async def _check(_key):
        return verdict
    monkeypatch.setattr(mss.platform_keys_service, "check_openrouter_key", _check)
    monkeypatch.setattr(mss, "_OPENROUTER_MODELS_URL", f"{server.url}/api/v1/models")
    server.verdict = verdict
    server.serve("anthropic/claude-sonnet-5", "qwen/qwen3-coder")
    return server


def _nothing_saved():
    return (
        all(db.get_setting_value(k, None) is None for k in _PLAIN)
        and not settings_service.get_openrouter_api_key()
    )


def _refused(resp, field):
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "model_source_refused"
    assert detail["field"] == field
    assert _nothing_saved()
    return detail["message"]


def _flag(client):
    return client.get("/api/settings/feature-flags").json()["model_source"]


# --- a working source finishes setup -----------------------------------------

def test_an_openrouter_key_finishes_setup_and_new_agents_run_on_it(client, openrouter):
    assert _flag(client) is None

    resp = client.put(ROUTE, json={"source": "openrouter", "api_key": KEY, "model": "anthropic/claude-sonnet-5"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["model"] == "openrouter/anthropic/claude-sonnet-5"
    assert resp.json()["default_runtime_changed"] is True
    assert KEY not in resp.text
    assert _flag(client) == "openrouter"
    assert settings_service.get_openrouter_api_key() == KEY
    # What a create with no runtime named resolves to, and that it is accepted.
    assert runtime_catalog.get_default_runtime() == "opencode"
    runtime_catalog.require_ready(runtime_catalog.get_default_runtime())


def test_a_local_model_finishes_setup(client, local):
    local.serve("qwen3.6:27b")
    resp = client.put(ROUTE, json={"source": "local", "base_url": f"{local.url}/", "model": "ollama/qwen3.6:27b"})

    assert resp.status_code == 200, resp.text
    assert local.paths == ["/v1/models"]
    assert settings_service.get_opencode_default_provider_base_url() == local.url
    assert runtime_catalog.opencode_model() == "ollama/qwen3.6:27b"
    assert _flag(client) == "local"


def test_an_address_that_already_ends_in_v1_is_asked_as_given(client, local):
    local.serve("m")
    assert client.put(ROUTE, json={"source": "local", "base_url": f"{local.url}/v1", "model": "m"}).status_code == 200
    assert local.paths == ["/v1/models"]


def test_an_untagged_ollama_model_is_found_under_latest(client, local):
    local.serve("gemma4:latest")
    assert client.put(ROUTE, json={"source": "local", "base_url": local.url, "model": "gemma4"}).status_code == 200


def test_an_openrouter_routing_variant_of_a_listed_model_is_accepted(client, openrouter):
    resp = client.put(ROUTE, json={"source": "openrouter", "api_key": KEY, "model": "openrouter/qwen/qwen3-coder:nitro"})
    assert resp.status_code == 200
    assert resp.json()["model"] == "openrouter/qwen/qwen3-coder:nitro"


# --- Claude is unchanged -------------------------------------------------------

def test_with_claude_connected_the_default_runtime_is_left_alone(client, openrouter, _clean):
    _clean["ready"] = True
    assert _flag(client) == "claude"
    resp = client.put(ROUTE, json={"source": "openrouter", "api_key": KEY, "model": "qwen/qwen3-coder"})
    assert resp.status_code == 200
    assert resp.json()["default_runtime_changed"] is False
    assert runtime_catalog.get_default_runtime() == "claude-code"
    assert _flag(client) == "claude"


# --- a source that does not work is refused, and nothing is stored -------------

def test_a_key_openrouter_refuses_is_not_saved(client, openrouter):
    openrouter.verdict.update(valid=False, error="OpenRouter rejected this key.")
    message = _refused(client.put(ROUTE, json={"source": "openrouter", "api_key": KEY, "model": "qwen/qwen3-coder"}), "api_key")
    assert message == "OpenRouter rejected this key."


def test_a_model_openrouter_does_not_have_is_refused_by_name(client, openrouter):
    message = _refused(client.put(ROUTE, json={"source": "openrouter", "api_key": KEY, "model": "nobody/nothing"}), "model")
    assert "nobody/nothing" in message


def test_an_unreadable_openrouter_model_list_saves_nothing(client, openrouter):
    openrouter.answer = (503, {}, b"")
    _refused(client.put(ROUTE, json={"source": "openrouter", "api_key": KEY, "model": "qwen/qwen3-coder"}), "model")


@pytest.mark.parametrize("key", ["", "  ", "sk-or v1"])
def test_a_key_that_cannot_be_one_is_refused_before_any_call(client, openrouter, key):
    _refused(client.put(ROUTE, json={"source": "openrouter", "api_key": key, "model": "qwen/qwen3-coder"}), "api_key")
    assert openrouter.paths == []


def test_a_server_without_the_model_is_refused_by_name(client, local):
    local.serve("other")
    assert "ollama pull wanted" in _refused(
        client.put(ROUTE, json={"source": "local", "base_url": local.url, "model": "wanted"}), "model")


@pytest.mark.parametrize("answer,words", [
    ((401, {}, b""), "asks for a key"),
    ((404, {}, b""), "not an OpenAI-compatible"),
    ((200, {}, b"<html>secret page</html>"), "not an OpenAI-compatible"),
    ((200, {}, b'{"data": 3}'), "not an OpenAI-compatible"),
    ((200, {}, b"[]"), "not an OpenAI-compatible"),
])
def test_an_answer_that_is_not_a_model_list_is_named(client, local, answer, words):
    local.answer = answer
    message = _refused(client.put(ROUTE, json={"source": "local", "base_url": local.url, "model": "m"}), "base_url")
    assert words in message
    assert "secret page" not in message


def test_a_redirect_is_not_followed(client, local):
    local.answer = (302, {"Location": f"{local.url}/elsewhere"}, b"")
    _refused(client.put(ROUTE, json={"source": "local", "base_url": local.url, "model": "m"}), "base_url")
    assert local.paths == ["/v1/models"]


def test_an_endless_body_is_cut_off(client, local, monkeypatch):
    monkeypatch.setattr(mss, "MAX_BODY_BYTES", 10)
    local.serve("a-model-name-longer-than-the-limit")
    _refused(client.put(ROUTE, json={"source": "local", "base_url": local.url,
                                     "model": "a-model-name-longer-than-the-limit"}), "base_url")


def test_nothing_listening_is_named(client, local):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    message = _refused(client.put(ROUTE, json={
        "source": "local", "base_url": f"http://127.0.0.1:{closed}", "model": "m"}), "base_url")
    assert "Couldn't connect" in message


@pytest.mark.parametrize("address", [
    "", "ollama:11434", "ftp://host", "http://", "http://host:notaport", "http://[::1", "http://ho st",
    # On the working server's own address, so only the rule under test refuses
    # them: a host that does not resolve is refused whatever else is wrong.
    "http://user:pw@{host}", "http://{host}/?a=b", "http://{host}/#x", "http://{host}?a=b", "ftp://{host}",
])
def test_an_address_that_is_not_one_is_refused(client, local, address):
    local.serve("m")
    address = address.format(host=local.url.removeprefix("http://"))
    message = _refused(client.put(ROUTE, json={"source": "local", "base_url": address, "model": "m"}), "base_url")
    assert "pw" not in message
    assert local.paths == []
    assert _nothing_saved()


def test_the_same_server_without_the_extras_is_accepted(client, local):
    """The control for the cases above: the server they point at does work."""
    local.serve("m")
    assert client.put(ROUTE, json={"source": "local", "base_url": local.url, "model": "m"}).status_code == 200


@pytest.mark.parametrize("runtimes, count", [
    ({"a": "opencode", "b": "claude-code", "c": "opencode"}, 2), ({"a": "claude-code"}, 0), ({}, 0), (None, None),
])
def test_the_answer_counts_the_agents_already_on_opencode(client, openrouter, monkeypatch, runtimes, count):
    """The saved default model reaches them on their next turn; the key or
    address only on a restart. The person who saved has to be told how many."""
    monkeypatch.setattr(mss.docker_service, "agent_container_runtimes", lambda: runtimes)
    resp = client.put(ROUTE, json={"source": "openrouter", "api_key": KEY, "model": "qwen/qwen3-coder"})
    assert resp.status_code == 200
    assert resp.json()["opencode_agents"] == count


def test_an_unreadable_docker_does_not_fail_the_save(client, openrouter, monkeypatch):
    def _down():
        raise RuntimeError("docker")
    monkeypatch.setattr(mss.docker_service, "agent_container_runtimes", _down)
    resp = client.put(ROUTE, json={"source": "openrouter", "api_key": KEY, "model": "qwen/qwen3-coder"})
    assert resp.status_code == 200 and resp.json()["opencode_agents"] is None


@pytest.mark.parametrize("model", ["", "   ", "two words", "/lead", "ollama/"])
def test_a_model_name_that_is_not_one_is_refused(client, local, model):
    _refused(client.put(ROUTE, json={"source": "local", "base_url": local.url, "model": model}), "model")
    assert local.paths == []


# --- which addresses may be asked ----------------------------------------------

def _resolves_to(monkeypatch, ip):
    async def _info(self, host, port, **_):
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]
    monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "getaddrinfo", _info)


@pytest.mark.parametrize("ip,words", [
    ("127.0.0.1", "localhost is the container"),
    ("::1", "localhost is the container"),
    ("::ffff:127.0.0.1", "localhost is the container"),
    ("0.0.0.0", "localhost is the container"),
    ("169.254.169.254", "can't be used"),
    ("::ffff:169.254.169.254", "can't be used"),
    ("fe80::1%eth0", "can't be used"),
])
def test_the_container_itself_and_the_metadata_address_are_never_asked(monkeypatch, ip, words):
    _resolves_to(monkeypatch, ip)
    with pytest.raises(mss.ModelSourceRefused, match=words):
        asyncio.run(mss._refuse_unusable_host("http://some-name:11434"))


@pytest.mark.parametrize("ip", ["192.168.1.20", "10.0.0.5", "172.17.0.1", "100.64.0.7", "8.8.8.8"])
def test_a_machine_on_the_network_may_be_asked(monkeypatch, ip):
    _resolves_to(monkeypatch, ip)
    asyncio.run(mss._refuse_unusable_host("http://some-name:11434"))


def test_the_address_is_judged_before_it_is_asked(client, server):
    """No stand-in here: the server runs on loopback, and is never called."""
    message = _refused(client.put(ROUTE, json={"source": "local", "base_url": server.url, "model": "m"}), "base_url")
    assert "localhost is the container" in message
    assert server.paths == []


def test_a_name_that_does_not_resolve_is_named(monkeypatch):
    async def _fail(self, *a, **k):
        raise socket.gaierror()
    monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "getaddrinfo", _fail)
    with pytest.raises(mss.ModelSourceRefused, match="nowhere.example"):
        asyncio.run(mss._refuse_unusable_host("http://nowhere.example:1"))


# --- what counts as a source ----------------------------------------------------

def test_a_key_alone_does_not_count_while_new_agents_default_to_claude(client):
    """A key saved in Settings with the default left on Claude Code: the next
    agent would be created on Claude Code and stay idle."""
    from services.settings_service import set_secret_setting
    set_secret_setting("openrouter_api_key", KEY)
    db.set_setting("platform_default_model_opencode", "openrouter/qwen/qwen3-coder")
    assert _flag(client) is None
    runtime_catalog.set_default_runtime("opencode")
    assert _flag(client) == "openrouter"


def test_a_local_model_with_no_address_does_not_count(client):
    db.set_setting("platform_default_model_opencode", "ollama/qwen3.6:27b")
    runtime_catalog.set_default_runtime("opencode")
    assert _flag(client) is None


# --- who may, and what is recorded ------------------------------------------------

def test_only_an_admin_may_connect_a_source(openrouter):
    resp = _client("user").put(ROUTE, json={"source": "openrouter", "api_key": KEY, "model": "qwen/qwen3-coder"})
    assert resp.status_code == 403
    assert openrouter.paths == []
    assert _nothing_saved()


def test_the_change_is_audited_without_the_key(client, openrouter, monkeypatch):
    from routers.settings import provider_keys
    seen = []

    async def _log(**kw):
        seen.append(kw)
    monkeypatch.setattr(provider_keys.platform_audit_service, "log", _log)
    client.put(ROUTE, json={"source": "openrouter", "api_key": KEY, "model": "qwen/qwen3-coder"})
    assert [e["details"]["setting"] for e in seen] == ["model_source"]
    assert seen[0]["details"]["default_runtime_changed"] is True
    assert KEY not in str(seen)


# --- the check ends before the browser gives up (30 s) ----------------------

def _within(seconds, coro):
    async def run():
        return await asyncio.wait_for(coro, seconds)
    return asyncio.run(run())


def test_a_name_lookup_that_never_answers_is_refused_in_time(monkeypatch):
    async def never(*a, **kw):
        await asyncio.sleep(60)

    async def check():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", never, raising=False)
        await mss._check_local("http://models.example.com:11434", "m")

    monkeypatch.setattr(mss, "CHECK_TIMEOUT_SECONDS", 0.2)
    with pytest.raises(mss.ModelSourceRefused) as refused:
        _within(5, check())
    assert refused.value.field == "base_url" and "in time" in refused.value.message


def test_a_server_that_trickles_its_answer_is_refused_in_time(monkeypatch):
    """Each read arrives within the limit; the whole answer does not."""
    async def trickle(reader, writer):
        try:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
            while True:
                writer.write(b" ")
                await writer.drain()
                await asyncio.sleep(0.05)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    async def allow(root):
        return None

    async def check():
        srv = await asyncio.start_server(trickle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        try:
            await mss._check_local(f"http://127.0.0.1:{port}", "m")
        finally:
            srv.close()

    monkeypatch.setattr(mss, "_refuse_unusable_host", allow)
    monkeypatch.setattr(mss, "CHECK_TIMEOUT_SECONDS", 0.3)
    with pytest.raises(mss.ModelSourceRefused) as refused:
        _within(5, check())
    assert refused.value.field == "base_url" and "in time" in refused.value.message


# ---------------------------------------------------------------------------
# A restart brings the new key or address to an agent already on OpenCode
# ---------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402
from unittest.mock import AsyncMock, MagicMock  # noqa: E402

from services import settings_service as settings_module  # noqa: E402
from services.agent_service import helpers as agent_helpers  # noqa: E402

ADDRESS = "http://model-host:11434/v1"


def _agent_container(env=None, labels=None, status="exited"):
    config = {"Env": [f"{k}={v}" for k, v in (env or {}).items()], "Labels": dict(labels or {})}
    return SimpleNamespace(status=status, id="c0ffee", attrs={"Config": config, "HostConfig": {}})


def _platform_source(monkeypatch, key="", address=""):
    monkeypatch.setattr(settings_service, "get_openrouter_api_key", lambda: key)
    monkeypatch.setattr(settings_service, "get_opencode_default_provider_base_url", lambda: address)


@pytest.mark.parametrize("env", [
    {},                                                        # created before anything was saved
    {"OPENROUTER_API_KEY": "sk-or-v1-the-old-key"},            # a replaced key
    {"OPENROUTER_API_KEY": KEY, "OPENCODE_DEFAULT_PROVIDER_BASE_URL": "http://old-host:11434/v1"},
    {"OPENCODE_DEFAULT_PROVIDER_BASE_URL": ADDRESS},           # the key is missing
])
def test_an_opencode_container_without_the_saved_key_and_address_is_drift(monkeypatch, env):
    _platform_source(monkeypatch, key=KEY, address=ADDRESS)
    container = _agent_container({"AGENT_RUNTIME": "opencode", **env})
    assert agent_helpers.check_opencode_provider_env_matches(container) is False


def test_a_setting_that_was_removed_is_drift_too(monkeypatch):
    _platform_source(monkeypatch)
    container = _agent_container({"AGENT_RUNTIME": "opencode", "OPENROUTER_API_KEY": KEY})
    assert agent_helpers.check_opencode_provider_env_matches(container) is False


@pytest.mark.parametrize("key,address", [(KEY, ADDRESS), (KEY, ""), ("", ADDRESS), ("", "")])
def test_what_a_recreate_writes_is_never_drift(monkeypatch, key, address):
    """The check and the writer agree, so a recreate is not followed by another."""
    _platform_source(monkeypatch, key=key, address=address)
    env = {"AGENT_RUNTIME": "opencode", "OPENROUTER_API_KEY": "stale", "OTHER": "kept"}
    settings_module.apply_opencode_provider_env(env, "opencode")
    assert agent_helpers.check_opencode_provider_env_matches(_agent_container(env)) is True


def test_the_runtime_label_alone_names_an_opencode_agent(monkeypatch):
    _platform_source(monkeypatch, key=KEY)
    container = _agent_container(labels={"trinity.agent-runtime": "opencode"})
    assert agent_helpers.check_opencode_provider_env_matches(container) is False


@pytest.mark.parametrize("runtime", ["claude-code", "gemini-cli", "codex", None])
def test_an_agent_on_another_runtime_is_never_drift(monkeypatch, runtime):
    _platform_source(monkeypatch, key=KEY, address=ADDRESS)
    env = {"AGENT_RUNTIME": runtime} if runtime else {}
    assert agent_helpers.check_opencode_provider_env_matches(_agent_container(env)) is True


def test_a_container_or_setting_that_cannot_be_read_is_never_drift(monkeypatch):
    def boom():
        raise RuntimeError("settings unreadable")

    assert agent_helpers.check_opencode_provider_env_matches(SimpleNamespace(attrs=None)) is True
    monkeypatch.setattr(settings_service, "get_openrouter_api_key", boom)
    container = _agent_container({"AGENT_RUNTIME": "opencode"})
    assert agent_helpers.check_opencode_provider_env_matches(container) is True


def _start(monkeypatch, container, ephemeral=None):
    """The real `start_agent_internal` with every other check satisfied."""
    from services.agent_service import lifecycle as lc

    recreated = []

    async def fake_recreate(agent_name, old_container, owner, **kwargs):
        recreated.append(agent_name)

    async def fake_start(c):
        c.status = "running"

    for name in (
        "check_shared_folder_mounts_match", "check_public_folder_mount_matches",
        "check_api_key_env_matches", "check_github_pat_env_matches",
        "check_resource_limits_match", "check_full_capabilities_match",
        "check_guardrails_env_matches", "check_agent_auth_token_env_matches",
        "check_pull_mode_env_matches", "check_agent_mcp_key_matches",
        "check_base_image_matches", "check_agent_name_env_matches",
    ):
        target = getattr(lc, name)
        monkeypatch.setattr(
            lc, name,
            AsyncMock(return_value=True) if asyncio.iscoroutinefunction(target) else MagicMock(return_value=True),
        )
    monkeypatch.setattr(lc, "get_agent_container", MagicMock(return_value=container))
    monkeypatch.setattr(lc, "container_reload", AsyncMock())
    monkeypatch.setattr(lc, "container_start", fake_start)
    monkeypatch.setattr(lc, "recreate_container_with_updated_config", fake_recreate)
    monkeypatch.setattr(lc, "clear_agent_runtime_state", MagicMock(), raising=False)
    monkeypatch.setattr(lc, "clear_agent_breakers", MagicMock(), raising=False)
    db_mock = MagicMock()
    db_mock.get_agent_owner.return_value = "owner"
    db_mock.get_agent_ephemeral_info.return_value = ephemeral
    monkeypatch.setattr(lc, "db", db_mock)
    for name in ("wait_for_agent_ready", "inject_assigned_credentials", "inject_assigned_skills",
                 "inject_read_only_hooks", "remove_read_only_hooks"):
        if hasattr(lc, name):
            target = getattr(lc, name)
            monkeypatch.setattr(
                lc, name,
                AsyncMock(return_value={"status": "stubbed"}) if asyncio.iscoroutinefunction(target)
                else MagicMock(return_value={"status": "stubbed"}),
            )
    asyncio.run(lc.start_agent_internal("worker"))
    return recreated


def test_a_stopped_opencode_agent_is_recreated_on_start_after_a_save(monkeypatch):
    """The saved line tells the admin to restart: a stop and start must deliver."""
    _platform_source(monkeypatch, key=KEY, address=ADDRESS)
    container = _agent_container({"AGENT_RUNTIME": "opencode", "OPENROUTER_API_KEY": "sk-or-v1-the-old-key"})
    assert _start(monkeypatch, container) == ["worker"]


def test_an_opencode_agent_that_has_the_saved_values_starts_as_it_is(monkeypatch):
    _platform_source(monkeypatch, key=KEY, address=ADDRESS)
    container = _agent_container({
        "AGENT_RUNTIME": "opencode", "OPENROUTER_API_KEY": KEY, "OPENCODE_DEFAULT_PROVIDER_BASE_URL": ADDRESS,
    })
    assert _start(monkeypatch, container) == []


def test_a_start_of_a_running_opencode_agent_never_recreates_it_for_a_save(monkeypatch):
    """The setting is fleet-wide: a start of a running agent must not end its turn."""
    _platform_source(monkeypatch, key=KEY, address=ADDRESS)
    container = _agent_container({"AGENT_RUNTIME": "opencode"}, status="running")
    assert _start(monkeypatch, container) == []


def test_a_stopped_claude_code_agent_is_not_recreated_for_a_save(monkeypatch):
    _platform_source(monkeypatch, key=KEY, address=ADDRESS)
    assert _start(monkeypatch, _agent_container({"AGENT_RUNTIME": "claude-code"})) == []


def test_a_stopped_ephemeral_opencode_agent_keeps_its_container(monkeypatch):
    """It has no volume: a recreate would destroy its workspace."""
    _platform_source(monkeypatch, key=KEY, address=ADDRESS)
    stopped = lambda: _agent_container({"AGENT_RUNTIME": "opencode"})  # noqa: E731
    assert _start(monkeypatch, stopped(), ephemeral={"is_ephemeral": True}) == []
    assert _start(monkeypatch, stopped(), ephemeral={"is_ephemeral": False}) == ["worker"]
