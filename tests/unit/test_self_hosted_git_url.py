"""
Tests for TRINITY_GIT_BASE_URL / TRINITY_GIT_API_BASE overrides (#387).

Acceptance criteria from the issue:
- `TRINITY_GIT_BASE_URL` (default `https://github.com`) — scheme+host for
  clone/push URLs.
- `TRINITY_GIT_API_BASE` (default `https://api.github.com`) — API endpoint.
- Backward compatibility: when env vars unset, behavior unchanged.

Covered surfaces:
- `src/backend/services/git_service.py:_git_remote_url`
- `src/backend/services/github_service.py:GitHubService.API_BASE`
- `src/backend/services/agent_service/crud.py` env propagation
- `docker/base-image/startup.sh` bash URL composition
"""
import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_STARTUP_SH = _PROJECT_ROOT / "docker" / "base-image" / "startup.sh"
_CRUD_PY = _PROJECT_ROOT / "src" / "backend" / "services" / "agent_service" / "crud.py"


# Modules the reload helpers below swap in sys.modules — restored after each test
# so a fresh import doesn't leak. `_reload_github_service()` deletes + reimports
# services.github_service (to rebind import-time class attrs like API_BASE) without
# restoring, leaking a NEW module and a NEW `OwnerType` enum; later files (e.g.
# test_fork_to_own) then compare their import-time `OwnerType` against the reloaded
# one by identity and silently skip owner-guard logic ("DID NOT RAISE HTTPException"
# under full-suite ordering). `_STUBBED_MODULE_NAMES` + `_restore_sys_modules` is
# the pattern tests/lint_sys_modules.py recognises (#762; precedent:
# test_telegram_webhook_backfill.py). (`_load_git_service` deletes
# services.git_service* inside a patch.dict context, which self-restores.)
_STUBBED_MODULE_NAMES = [
    "services.github_service",
]


@pytest.fixture(autouse=True)
def _restore_sys_modules():
    """Snapshot sys.modules for the reload helpers before each test and restore
    after, so the reloaded services.github_service stays file-local."""
    saved = {name: sys.modules.get(name) for name in _STUBBED_MODULE_NAMES}
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


# ---------------------------------------------------------------------------
# git_service._git_remote_url — Python helper
# ---------------------------------------------------------------------------


def _load_git_service():
    """Import services.git_service with heavy deps mocked.

    Mirrors the pattern in tests/unit/test_github_init_push.py.
    Re-imports on every call so env-var changes take effect.
    """
    mock_modules = {}
    for mod in [
        "docker", "docker.errors", "docker.types",
        "redis", "redis.asyncio",
        "database",
        "services.docker_service",
    ]:
        mock_modules[mod] = Mock()

    mock_modules["database"].db = Mock()
    mock_modules["database"].AgentGitConfig = Mock
    mock_modules["database"].GitSyncResult = Mock

    with patch.dict("sys.modules", mock_modules):
        for key in list(sys.modules.keys()):
            if key.startswith("services.git_service"):
                del sys.modules[key]
        import services.git_service as gs
    return gs


@pytest.fixture
def unset_git_env(monkeypatch):
    """Guarantee TRINITY_GIT_* env vars are unset for the test body."""
    monkeypatch.delenv("TRINITY_GIT_BASE_URL", raising=False)
    monkeypatch.delenv("TRINITY_GIT_API_BASE", raising=False)


# ent#615 rewrote this block. `_git_remote_url(pat, repo)` is GONE — it was the
# chokepoint that embedded `oauth2:<pat>@` in every persisted remote, and a
# persisted remote is read by `ps`, by the orphan sweep's reaped-cmdline
# logging and by git's own stderr. `_credentialless_remote_url(repo)` is the
# only remote-URL builder left; the credential arrives per-operation through
# the `trinity` git credential helper. #387's base-URL composition is
# unchanged and is what these still pin.


def test_remote_url_default_is_github(unset_git_env):
    """#387 backward-compat: default composition still points at github.com."""
    gs = _load_git_service()
    assert gs._credentialless_remote_url("owner/repo") == (
        "https://github.com/owner/repo.git"
    )


def test_remote_url_respects_gitea_override(monkeypatch):
    """Dev/self-host: gitea base URL is honored end-to-end."""
    monkeypatch.setenv("TRINITY_GIT_BASE_URL", "http://trinity-gitea-dev:3000")
    gs = _load_git_service()
    assert gs._credentialless_remote_url("owner/repo") == (
        "http://trinity-gitea-dev:3000/owner/repo.git"
    )


def test_remote_url_preserves_https_override(monkeypatch):
    """GHES override keeps the https scheme (no forced downgrade)."""
    monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://ghes.example.com")
    gs = _load_git_service()
    assert gs._credentialless_remote_url("owner/repo") == (
        "https://ghes.example.com/owner/repo.git"
    )


def test_remote_url_strips_trailing_slash(monkeypatch):
    """A trailing slash in the base URL must not produce `//owner/...`."""
    monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitea.example.com/")
    gs = _load_git_service()
    assert gs._credentialless_remote_url("owner/repo") == (
        "https://gitea.example.com/owner/repo.git"
    )


def test_the_token_bearing_builder_is_gone(unset_git_env):
    """ent#615 AC1: no builder in git_service produces userinfo at all."""
    gs = _load_git_service()
    assert not hasattr(gs, "_git_remote_url"), (
        "_git_remote_url is back — every remote it builds carries the platform "
        "token into .git/config and into git's child argv"
    )
    for repo in ("owner/repo", "o/r.git"):
        assert "@" not in gs._credentialless_remote_url(repo)


# ---------------------------------------------------------------------------
# github_service.GitHubService.API_BASE — class attr bound at import time
# ---------------------------------------------------------------------------


def _reload_github_service():
    """Fresh import of services.github_service (API_BASE is bound at import)."""
    for key in list(sys.modules.keys()):
        if key.startswith("services.github_service"):
            del sys.modules[key]
    backend = str(_PROJECT_ROOT / "src" / "backend")
    if backend not in sys.path:
        sys.path.insert(0, backend)
    return importlib.import_module("services.github_service")


def test_github_service_api_base_default(unset_git_env):
    """Default API_BASE is the public GitHub API."""
    ghs = _reload_github_service()
    assert ghs.GitHubService.API_BASE == "https://api.github.com"


def test_github_service_api_base_override(monkeypatch):
    """TRINITY_GIT_API_BASE swaps the API endpoint at import time."""
    monkeypatch.setenv(
        "TRINITY_GIT_API_BASE", "http://trinity-gitea-dev:3000/api/v1"
    )
    ghs = _reload_github_service()
    assert (
        ghs.GitHubService.API_BASE == "http://trinity-gitea-dev:3000/api/v1"
    )


# ---------------------------------------------------------------------------
# crud.py env propagation — source-level assertion
# ---------------------------------------------------------------------------
#
# Rationale: create_agent_internal pulls in half the backend (DB, Docker,
# templating). A full unit test would need extensive fixtures for a
# 3-line change. Pin the behavior via source inspection instead — a
# refactor that removes the propagation still breaks this test.


def test_crud_propagates_base_url_env():
    text = _CRUD_PY.read_text()
    # §11.22: read through git_host_settings, which owns TRINITY_GIT_BASE_URL
    # (and the GitLab-platform rule that templates still come from github.com).
    assert (
        "os.getenv('TRINITY_GIT_BASE_URL')" in text
        or 'os.getenv("TRINITY_GIT_BASE_URL")' in text
        or "git_host_settings.template_base_url()" in text
    ), "crud.py no longer reads TRINITY_GIT_BASE_URL"
    assert (
        "env_vars['TRINITY_GIT_BASE_URL']" in text
        or 'env_vars["TRINITY_GIT_BASE_URL"]' in text
    ), "crud.py no longer writes TRINITY_GIT_BASE_URL into agent env_vars"


# ---------------------------------------------------------------------------
# startup.sh — bash URL composition
# ---------------------------------------------------------------------------
#
# We extract the exact composition snippet from startup.sh and run it in a
# fresh bash with controlled env. If the snippet drifts, the test breaks —
# which is the point.

# ent#615: there is ONE composition and it carries no credential. The
# `oauth2:${GITHUB_PAT}@` branch that used to sit beside this is what put the
# platform token in `.git/config` and in `git-remote-https`'s argv on every
# fetch. #387's base-URL composition — the thing this file is actually about —
# is unchanged.
_COMPOSE_SNIPPET = r'''
GIT_BASE_URL="${TRINITY_GIT_BASE_URL:-https://github.com}"
GIT_BASE_URL="${GIT_BASE_URL%/}"
GIT_HOST_PATH="${GIT_BASE_URL#*://}"
GIT_SCHEME="${GIT_BASE_URL%%://*}"
CLONE_URL="${GIT_SCHEME}://${GIT_HOST_PATH}/${GITHUB_REPO}.git"
printf '%s' "$CLONE_URL"
'''


def _run_snippet(env_overrides):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "GITHUB_PAT": "p",
        "GITHUB_REPO": "o/r",
    }
    env.update(env_overrides)
    result = subprocess.run(
        ["bash", "-c", _COMPOSE_SNIPPET],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_startup_snippet_matches_startup_sh():
    """Guard: the snippet under test still matches the real script."""
    sh = _STARTUP_SH.read_text()
    assert 'GIT_BASE_URL="${TRINITY_GIT_BASE_URL:-https://github.com}"' in sh
    assert 'GIT_BASE_URL="${GIT_BASE_URL%/}"' in sh
    assert 'GIT_HOST_PATH="${GIT_BASE_URL#*://}"' in sh
    assert 'GIT_SCHEME="${GIT_BASE_URL%%://*}"' in sh
    assert (
        'CLONE_URL="${GIT_SCHEME}://${GIT_HOST_PATH}/${GITHUB_REPO}.git"' in sh
    )
    # ent#615 AC1: and the token-bearing form is not merely unused, it is gone.
    assert "oauth2:${GITHUB_PAT}@" not in sh


def test_startup_sh_default_clone_url():
    """#387 backward-compat: unset env yields the classic GitHub URL."""
    out = _run_snippet({})
    assert out == "https://github.com/o/r.git"


def test_startup_sh_respects_base_url_override():
    """Dev/self-host: gitea base URL flows all the way to CLONE_URL."""
    out = _run_snippet(
        {"TRINITY_GIT_BASE_URL": "http://trinity-gitea-dev:3000"}
    )
    assert out == "http://trinity-gitea-dev:3000/o/r.git"


def test_startup_sh_strips_trailing_slash_in_base_url():
    """No `//o/r` when the operator leaves a trailing slash."""
    out = _run_snippet(
        {"TRINITY_GIT_BASE_URL": "https://gitea.example.com/"}
    )
    assert out == "https://gitea.example.com/o/r.git"


def test_startup_sh_shellcheck_clean():
    """shellcheck must still be happy with startup.sh (skipped if not installed)."""
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    result = subprocess.run(
        ["shellcheck", str(_STARTUP_SH)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"shellcheck failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
