"""trinity-enterprise#1350 item B: the platform sends a managed agent's level as
a bare name, and the agent server gives it its provider.

A `provider/model` id on a managed agent is refused, the managed provider's own
included, so no caller can name another payer. An unmanaged agent keeps today's
rule: a bare name is refused, a `provider/model` id runs.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_agent`

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from _ent1350_agent import LEVELS, OTHER_KEY, Container, managed_baseline  # noqa: E402
from agent_server.models import ModelRequest  # noqa: E402
from agent_server.routers import chat  # noqa: E402
from agent_server.services.opencode_runtime import agent_state  # noqa: E402

pytestmark = pytest.mark.unit

FOREIGN = ("openrouter/vendor/model-x", "anthropic/claude-sonnet-5", "managed/level-a", "/level-a")


@pytest.fixture
def managed(monkeypatch, tmp_path):
    return Container(monkeypatch, tmp_path, managed_baseline())


@pytest.mark.asyncio
@pytest.mark.parametrize("level", LEVELS)
async def test_a_bare_level_runs_on_the_managed_provider(managed, level):
    _text, _log, metadata, _session = await managed.run(level)
    assert managed.flag("-m") == f"managed/{level}"
    assert managed.top["model"] == f"managed/{level}"
    assert metadata.model_name == level


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [*FOREIGN, "level-z", "level-a level-b"])
async def test_any_other_name_is_refused_before_a_process_starts(managed, model):
    with pytest.raises(HTTPException) as exc:
        await managed.run(model)
    assert exc.value.status_code == 400
    assert "level-a, level-b, level-c" in exc.value.detail
    assert managed.calls == []


@pytest.mark.asyncio
async def test_a_refused_model_does_not_stay_on_the_chat(managed):
    with pytest.raises(HTTPException):
        await managed.runtime.execute("hello", model=FOREIGN[0])
    await managed.runtime.execute("hello")
    assert managed.flag("-m") == "managed/level-b"


@pytest.mark.asyncio
async def test_a_chat_keeps_its_session_on_its_level(managed):
    await managed.runtime.execute("hello", model="level-a", continue_session=True)
    await managed.runtime.execute("again", model="level-a", continue_session=True)
    assert managed.flag("--session") == "ses_1"


@pytest.mark.asyncio
@pytest.mark.parametrize("model,ok", [("level-a", False), ("anthropic/claude-sonnet-5", True)])
async def test_an_unmanaged_agent_keeps_the_provider_model_rule(monkeypatch, tmp_path, model, ok):
    c = Container(monkeypatch, tmp_path, {"AGENT_RUNTIME": "opencode", "ANTHROPIC_API_KEY": OTHER_KEY})
    if ok:
        await c.run(model)
        assert c.flag("-m") == model
        return
    with pytest.raises(HTTPException) as exc:
        await c.run(model)
    assert exc.value.status_code == 400
    assert "is missing a provider prefix" in exc.value.detail


@pytest.mark.asyncio
async def test_the_model_endpoint_offers_and_takes_levels(managed, monkeypatch):
    monkeypatch.setattr(agent_state, "agent_runtime", "opencode")
    body = await chat.get_model()
    assert body["model"] == "level-b"
    assert body["available_models"] == list(LEVELS)
    assert (await chat.set_model(ModelRequest(model="level-c")))["model"] == "level-c"
    for model in FOREIGN:
        with pytest.raises(HTTPException) as exc:
            await chat.set_model(ModelRequest(model=model))
        assert exc.value.status_code == 400
    assert agent_state.current_model == "level-c"


@pytest.mark.asyncio
async def test_the_model_endpoint_answers_when_the_source_is_incomplete(monkeypatch, tmp_path):
    Container(monkeypatch, tmp_path, managed_baseline(TRINITY_MODEL_SOURCE_MODELS=None))
    monkeypatch.setattr(agent_state, "agent_runtime", "opencode")
    assert (await chat.get_model())["available_models"] == []
    with pytest.raises(HTTPException):
        await chat.set_model(ModelRequest(model="openrouter/vendor/model-x"))


# ---------------------------------------------------------------------------
# A turn that names no model
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("blank", [None, "", "  "])
@pytest.mark.parametrize("path", ["chat", "headless"])
@pytest.mark.parametrize("where", ["baseline", ".env"])
async def test_a_blank_model_is_the_level_and_never_the_old_pin(monkeypatch, tmp_path, blank, path, where):
    pin = "openrouter/vendor/model-x"
    over = {"AGENT_RUNTIME_MODEL": pin} if where == "baseline" else {}
    dotenv = "" if over else f'AGENT_RUNTIME_MODEL="{pin}"\nTRINITY_MODEL_SOURCE_MODEL="level-a"\n'
    c = Container(monkeypatch, tmp_path, managed_baseline(**over), dotenv=dotenv)
    if path == "chat":
        await c.runtime.execute("hello", model=blank)
    else:
        await c.run(blank)
    assert c.flag("-m") == c.top["model"] == "managed/level-b"
    assert c.top["agent"][c.flag("--agent")]["model"] == "managed/level-b"
    assert pin not in str([c.last["cmd"], c.last["raw"], c.last["top"]])


# ---------------------------------------------------------------------------
# Through the routes the backend calls
# ---------------------------------------------------------------------------

@pytest.fixture
def routes(monkeypatch):
    """The real chat router over HTTP, on the container's own runtime."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    def client(container):
        monkeypatch.setattr(agent_state, "agent_runtime", "opencode")
        monkeypatch.setattr(chat, "get_runtime", lambda: container.runtime)
        app = FastAPI()
        app.include_router(chat.router)
        return TestClient(app)

    return client


ROUTES = ("/api/chat", "/api/task")


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("sent,ran", [("level-c", "level-c"), (None, "level-b"), ("", "level-b")])
def test_a_bare_level_through_the_route_gets_its_provider(managed, routes, route, sent, ran):
    answer = routes(managed).post(route, json={"message": "hello", "model": sent})
    assert answer.status_code == 200, answer.text
    assert answer.json()["response"] == "ok"
    assert answer.json()["metadata"]["model_name"] == ran
    assert managed.flag("-m") == f"managed/{ran}"


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("model", [*FOREIGN, "level-z"])
def test_any_other_model_through_the_route_is_refused(managed, routes, route, model):
    client = routes(managed)
    answer = client.post(route, json={"message": "hello", "model": model})
    assert answer.status_code == 400
    assert "level-a, level-b, level-c" in answer.json()["detail"]
    assert managed.calls == []
    # and it does not stay for the next turn
    assert client.post(route, json={"message": "hello"}).status_code == 200
    assert managed.flag("-m") == "managed/level-b"


def test_a_level_chosen_on_the_model_route_runs_the_next_chat(managed, routes):
    client = routes(managed)
    assert client.put("/api/model", json={"model": "level-c"}).status_code == 200
    assert client.put("/api/model", json={"model": "managed/level-a"}).status_code == 400
    assert client.post("/api/chat", json={"message": "hello"}).status_code == 200
    assert managed.flag("-m") == "managed/level-c"


@pytest.mark.parametrize("route", ROUTES)
def test_an_unmanaged_agent_still_refuses_a_bare_name_through_the_route(monkeypatch, tmp_path, routes, route):
    c = Container(monkeypatch, tmp_path, {"AGENT_RUNTIME": "opencode", "ANTHROPIC_API_KEY": OTHER_KEY})
    answer = routes(c).post(route, json={"message": "hello", "model": "level-a"})
    assert answer.status_code == 400 and "is missing a provider prefix" in answer.json()["detail"]
    assert c.calls == []
