"""The bind destination shape has one source: utils/git_host_settings.py.

The UI pre-validates the destination before a token goes over the wire. It
reads the accepted shape from `GET /api/agents/{name}/git/bind-to-own-repo/
destination-shape` instead of carrying its own copy of the pattern, so a
GitLab platform's nested group paths are accepted in the form exactly when
the API accepts them (requirements/github.md §11.22).

src/frontend/tests/fixtures/repoPathShapes.json holds the pattern strings and
accept/reject vectors both test suites run: this file pins that the backend
sends those strings and that Python agrees with every vector; the frontend
spec pins that JavaScript's RegExp agrees with the same vectors.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")
os.environ.setdefault("AGENT_AUTH_SECRET", "0" * 64)
os.environ.setdefault("TRINITY_DB_PATH", str(Path(tempfile.gettempdir()) / "trinity_test_bind_shape.db"))

_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = str(_ROOT / "src" / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

from utils import git_host_settings as ghs  # noqa: E402

_FIXTURE = json.loads((_ROOT / "src/frontend/tests/fixtures/repoPathShapes.json").read_text())
_CHECK = {"github": ghs.is_github_repo, "gitlab": ghs.is_valid_repo_path}
_REGEX = {"github": ghs.GITHUB_REPO_RE, "gitlab": ghs._REPO_PATH_RE}
_PLATFORM = {"github": None, "gitlab": "https://gitlab.com"}

# Constructs Python's re accepts and JavaScript's RegExp reads differently or
# not at all. A pattern sent to the browser must use none of them.
_PYTHON_ONLY = ("(?P<", "(?P=", "\\A", "\\Z", "(?i", "(?m", "(?s", "(?x", "(?a", "(?L", "(?u", "(?#", "\\p{")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("TRINITY_GIT_PROVIDER", "TRINITY_GIT_BASE_URL", "TRINITY_GIT_API_BASE"):
        monkeypatch.delenv(name, raising=False)


def _on(provider, monkeypatch):
    if _PLATFORM[provider]:
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", _PLATFORM[provider])


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_the_shape_follows_the_platform_and_carries_the_enforced_pattern(provider, monkeypatch):
    _on(provider, monkeypatch)
    shape = ghs.destination_shape()
    assert shape["provider"] == provider
    assert shape["pattern"] == _REGEX[provider].pattern
    assert shape["format"] and shape["example"] and shape["message"]
    assert _CHECK[provider](shape["example"]), "the example must itself be accepted"


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_the_fixture_both_suites_read_is_the_pattern_the_backend_sends(provider):
    assert _FIXTURE[provider]["pattern"] == _REGEX[provider].pattern


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_python_agrees_with_every_shared_vector(provider):
    for value in _FIXTURE[provider]["accept"]:
        assert _CHECK[provider](value), value
    for value in _FIXTURE[provider]["reject"]:
        assert not _CHECK[provider](value), value


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_the_pattern_sent_to_the_browser_uses_no_python_only_syntax(provider, monkeypatch):
    _on(provider, monkeypatch)
    pattern = ghs.destination_shape()["pattern"]
    assert pattern.startswith("^") and pattern.endswith("$")
    assert not [c for c in _PYTHON_ONLY if c in pattern]


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_the_ui_message_is_the_refusal_the_api_raises(provider, monkeypatch):
    from pydantic import ValidationError
    from models import BindAgentRepoRequest

    _on(provider, monkeypatch)
    with pytest.raises(ValidationError) as exc:
        BindAgentRepoRequest(destination_repo="name-only")
    assert ghs.destination_shape()["message"] in str(exc.value)


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_the_model_accepts_exactly_the_shared_vectors(provider, monkeypatch):
    from pydantic import ValidationError
    from models import BindAgentRepoRequest

    _on(provider, monkeypatch)
    for value in _FIXTURE[provider]["accept"]:
        assert BindAgentRepoRequest(destination_repo=value).destination_repo == value
    for value in _FIXTURE[provider]["reject"]:
        with pytest.raises(ValidationError):
            BindAgentRepoRequest(destination_repo=value)


def test_the_route_answers_with_the_platform_shape(monkeypatch):
    from routers import git as git_router

    monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
    out = asyncio.run(git_router.get_bind_destination_shape("cornelius"))
    assert out == {"agent_name": "cornelius", **ghs.destination_shape()}
    assert out["provider"] == "gitlab"


def test_the_route_is_read_scoped_and_interactive_like_the_bind_it_serves():
    from fastapi.routing import APIRoute
    from routers import git as git_router

    routes = {r.path: r for r in git_router.router.routes if isinstance(r, APIRoute)}
    shape = routes["/api/agents/{agent_name}/git/bind-to-own-repo/destination-shape"]
    status = routes["/api/agents/{agent_name}/git/bind-to-own-repo/status"]
    bind = routes["/api/agents/{agent_name}/git/bind-to-own-repo"]
    assert shape.methods == {"GET"}
    # By name: another suite may re-import `dependencies`, so identity is not stable.
    names = lambda r: [d.call.__name__ for d in r.dependant.dependencies]  # noqa: E731
    assert "require_interactive" in names(shape) and "require_interactive" in names(bind)
    # The agent read gate is the status route's (AuthorizedAgentByName).
    assert [n for n in names(shape) if n != "require_interactive"] == names(status)
