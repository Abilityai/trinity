"""Template reads that reach the network run off the event loop (#4671).

The stall probe (`services/loop_health.py`, #4674) named these on a running
instance, each with the frame that held the worker:

- `GET /api/templates` -> `get_all_templates` -> the registry URL check ->
  `socket.getaddrinfo`: 11,164 ms with a slow resolver.
- agent create -> `_resolve_template` -> `_resolve_github_repo_and_pat` ->
  `get_github_template` -> an HTTPS read of `template.yaml`: 227 ms.

Both handlers are coroutines, so the blocking read stopped every other request
on that worker for as long as the network took. `template_registry_service`
already assumed a threadpool ("`get_all_templates()` is sync, so FastAPI runs
it in a threadpool"); the route being `async def` made that untrue.

Each test asserts the THREAD the blocking read ran on, and that the loop kept
running other work while it did.
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit

_BLOCK_S = 0.2


class _Seen:
    def __init__(self):
        self.threads = []

    def block(self):
        self.threads.append(threading.get_ident())
        time.sleep(_BLOCK_S)   # a resolver or an HTTPS read that takes its time


async def _run_beside_a_ticker(coro):
    """Run `coro` beside a 5 ms ticker. Returns `(result, ticks, loop thread)`.
    A blocked loop runs the ticker about zero times; a free one, many."""
    ticks = 0
    done = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not done.is_set():
            await asyncio.sleep(0.005)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        result = await coro
    finally:
        done.set()
        await task
    return result, ticks, threading.get_ident()


def _assert_off_the_loop(seen: _Seen, ticks: int, loop_thread: int):
    assert seen.threads, "the blocking read was never reached"
    assert all(t != loop_thread for t in seen.threads), (
        "the read ran on the event loop's own thread"
    )
    assert ticks >= (_BLOCK_S / 0.005) / 4, f"the loop ran other work only {ticks} time(s)"


def _user():
    from models import User

    return User(id=1, username="owner", role="creator")


class TestTemplateRoutes:
    def test_the_catalog_is_read_off_the_event_loop(self, monkeypatch):
        from routers import templates as router

        seen = _Seen()

        def slow_catalog():
            seen.block()
            return [{"id": "local:b", "display_name": "B", "priority": 2},
                    {"id": "local:a", "display_name": "A", "priority": 1}]

        monkeypatch.setattr(router, "get_all_templates", slow_catalog)
        monkeypatch.setattr(router.template_source_policy, "annotate_templates",
                            lambda user, templates: templates)

        result, ticks, loop_thread = asyncio.run(
            _run_beside_a_ticker(router.list_templates(current_user=_user())))

        _assert_off_the_loop(seen, ticks, loop_thread)
        # The answer is unchanged: sorted by priority, then name.
        assert [t["id"] for t in result] == ["local:a", "local:b"]

    def test_one_github_template_is_read_off_the_event_loop(self, monkeypatch):
        from routers import templates as router

        seen = _Seen()

        def slow_one(template_id):
            seen.block()
            return {"id": template_id}

        monkeypatch.setattr(router, "get_github_template", slow_one)

        result, ticks, loop_thread = asyncio.run(
            _run_beside_a_ticker(router.get_template("github:owner/repo",
                                                     current_user=_user())))

        _assert_off_the_loop(seen, ticks, loop_thread)
        assert result == {"id": "github:owner/repo"}

    def test_one_local_template_is_read_off_the_event_loop(self, monkeypatch):
        from routers import templates as router

        seen = _Seen()

        def slow_one(template_id):
            seen.block()
            return {"id": template_id}

        monkeypatch.setattr(router, "get_local_template", slow_one)

        result, ticks, loop_thread = asyncio.run(
            _run_beside_a_ticker(router.get_template("local:demo", current_user=_user())))

        _assert_off_the_loop(seen, ticks, loop_thread)
        assert result == {"id": "local:demo"}

    def test_an_unknown_template_is_still_404(self, monkeypatch):
        from fastapi import HTTPException
        from routers import templates as router

        monkeypatch.setattr(router, "get_github_template", lambda template_id: None)

        with pytest.raises(HTTPException) as refused:
            asyncio.run(router.get_template("github:owner/missing", current_user=_user()))
        assert refused.value.status_code == 404


class _Stop(Exception):
    """Ends the create right after the read under test."""


async def _stops(coro):
    with pytest.raises(_Stop):
        await coro


class TestAgentCreate:
    def _config(self, **extra):
        from models import AgentConfig

        return AgentConfig(name="t4671", template="github:owner/repo", **extra)

    def test_the_github_template_is_resolved_off_the_event_loop(self, monkeypatch):
        from services.agent_service import crud

        seen = _Seen()

        def slow_resolve(config, current_user, template_lookup, repo_path):
            seen.block()
            seen.args = (template_lookup, repo_path)
            raise _Stop()

        monkeypatch.setattr(crud, "_resolve_github_repo_and_pat", slow_resolve)

        _, ticks, loop_thread = asyncio.run(_run_beside_a_ticker(
            _stops(crud._resolve_template(self._config(), _user()))))

        _assert_off_the_loop(seen, ticks, loop_thread)
        # The same arguments reach it as before.
        assert seen.args == ("github:owner/repo", "owner/repo")

    def test_a_copy_reads_the_catalog_entry_off_the_event_loop(self, monkeypatch):
        from services.agent_service import crud

        seen = _Seen()

        def slow_entry(template_lookup):
            seen.block()
            raise _Stop()

        monkeypatch.setattr(crud, "get_github_template", slow_entry)

        _, ticks, loop_thread = asyncio.run(_run_beside_a_ticker(
            _stops(crud._resolve_template(self._config(import_intent="copy"), _user()))))

        _assert_off_the_loop(seen, ticks, loop_thread)
