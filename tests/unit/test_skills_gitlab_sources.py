"""Skills-library sources on gitlab.com, cloned with a dedicated GitLab token.

The skills library accepted only github.com sources and cloned private ones
with the GitHub PAT. This adds exactly one host — gitlab.com — under the same
SSRF rules, and a separate credential-bearing setting ``gitlab_pat``. The
properties pinned here:

* **URL allowlist.** https://gitlab.com/<group>[/<subgroup>...]/<project>(.git)
  is accepted; lookalikes, subdomains, http, ports, embedded credentials, UI
  routes and private resolution are refused; the optional
  ``TRINITY_SKILLS_GITLAB_GROUPS`` knob narrows by group prefix on whole path
  segments.
* **Credential routing.** Each token goes only to its own host: the GitHub PAT
  to github.com, the GitLab token to gitlab.com (basic-auth user ``oauth2``),
  nothing to any other host and never across.
* **No leak.** The token travels in the git child's environment, never argv or
  the URL, and an error that echoes it comes back masked.
* **Encrypted at rest.** ``gitlab_pat`` follows the secret-settings policy:
  sink guard, ``*_encrypted`` rename, lazy migration, env fallback, rotation.
"""

from __future__ import annotations

import base64
import importlib
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

_BACKEND = str(Path(__file__).resolve().parents[2] / "src" / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("CREDENTIAL_ENCRYPTION_KEY", "ab" * 32)

pytestmark = pytest.mark.unit

GITLAB_TOKEN = "glpat-placeholder-token-0000"
GITHUB_TOKEN = "ghp_placeholder_token_0000"


@pytest.fixture(autouse=True)
def _real_modules_not_stubs(monkeypatch):
    """Evict import-time ``sys.modules`` stubs other files install (#1898).

    A stub has no ``__file__``; ``monkeypatch.delitem`` undoes the eviction at
    teardown so this file cannot become the next source of pollution.
    """
    for name in (
        "utils.url_validation",
        "services.skill_service",
        "services.skill_source_clone",
        "services.settings_service",
    ):
        mod = sys.modules.get(name)
        if mod is not None and getattr(mod, "__file__", None) is None:
            monkeypatch.delitem(sys.modules, name, raising=False)
    yield


@pytest.fixture
def uv(monkeypatch):
    """The real url_validation module with DNS answering a public address."""
    mod = importlib.import_module("utils.url_validation")
    monkeypatch.delenv("TRINITY_SKILLS_GITLAB_GROUPS", raising=False)
    monkeypatch.setattr(
        mod.socket, "getaddrinfo",
        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 0))],
    )
    return mod


# =============================================================================
# URL allowlist
# =============================================================================

class TestGitLabUrlValidation:

    @pytest.mark.parametrize("url", [
        "https://gitlab.com/example-group/skills",
        "https://gitlab.com/example-group/skills.git",
        "https://gitlab.com/example-group/skills/",
        "https://gitlab.com/example-group/sub/skills",
        "https://gitlab.com/example-group/sub/deeper/skills.git",
        "https://GitLab.com/Example-Group/Skills",
    ])
    def test_project_urls_are_accepted_unchanged(self, uv, url):
        assert uv.validate_skills_library_url(url) == url

    def test_schemeless_gitlab_is_read_as_https(self, uv):
        assert (
            uv.validate_skills_library_url("gitlab.com/example-group/skills")
            == "https://gitlab.com/example-group/skills"
        )

    @pytest.mark.parametrize("url", [
        "https://gitlab.com.evil.example/example-group/skills",
        "https://evilgitlab.com/example-group/skills",
        "https://www.gitlab.com/example-group/skills",
        "https://sub.gitlab.com/example-group/skills",
        "https://gitlab.example.com/example-group/skills",
        "https://evil.example/?x=gitlab.com/example-group/skills",
    ])
    def test_lookalikes_and_subdomains_are_refused(self, uv, url):
        with pytest.raises(ValueError, match="github.com or gitlab.com"):
            uv.validate_skills_library_url(url)

    def test_http_is_refused(self, uv):
        with pytest.raises(ValueError, match="HTTPS"):
            uv.validate_skills_library_url("http://gitlab.com/example-group/skills")

    @pytest.mark.parametrize("url", [
        "https://oauth2:secret-value@gitlab.com/example-group/skills",
        "https://secret-value@gitlab.com/example-group/skills",
    ])
    def test_embedded_credentials_are_refused_and_not_echoed(self, uv, url):
        with pytest.raises(ValueError) as exc:
            uv.validate_skills_library_url(url)
        assert "credentials" in str(exc.value)
        assert "secret-value" not in str(exc.value)

    @pytest.mark.parametrize("url", [
        "https://gitlab.com:8443/example-group/skills",
        "https://gitlab.com/example-group",
        "https://gitlab.com/",
        "https://gitlab.com/example-group/skills/-/tree/main",
        "https://gitlab.com/example-group/../skills",
        "https://gitlab.com/example-group//skills",
        "https://gitlab.com/example-group/skills?ref=main",
        "https://gitlab.com/example-group/skills#readme",
    ])
    def test_non_project_shapes_are_refused(self, uv, url):
        with pytest.raises(ValueError):
            uv.validate_skills_library_url(url)

    def test_private_resolution_is_refused(self, uv, monkeypatch):
        monkeypatch.setattr(
            uv.socket, "getaddrinfo",
            lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))],
        )
        with pytest.raises(ValueError, match="internal address"):
            uv.validate_skills_library_url("https://gitlab.com/example-group/skills")

    def test_github_behaviour_is_unchanged(self, uv):
        assert uv.validate_skills_library_url("https://github.com/o/r") == "https://github.com/o/r"
        assert uv.validate_skills_library_url("owner/repo") == "owner/repo"
        # A credential on a GitHub URL is still the router's
        # reject_embedded_credentials call to refuse, as before.
        assert uv.validate_skills_library_url("https://tok@github.com/o/r") == "https://tok@github.com/o/r"


class TestGitLabGroupAllowlist:

    def test_unset_admits_any_project(self, uv):
        assert uv.skills_gitlab_allowed_groups() == []
        uv.validate_skills_library_url("https://gitlab.com/anyone/anything")

    def test_prefix_admits_projects_under_it(self, uv, monkeypatch):
        monkeypatch.setenv("TRINITY_SKILLS_GITLAB_GROUPS", " Example-Group/Skills/ , other-group ")
        assert uv.skills_gitlab_allowed_groups() == ["example-group/skills", "other-group"]
        uv.validate_skills_library_url("https://gitlab.com/example-group/skills/team-a")
        uv.validate_skills_library_url("https://gitlab.com/EXAMPLE-GROUP/skills/team-a/deep.git")
        uv.validate_skills_library_url("https://gitlab.com/other-group/repo")

    @pytest.mark.parametrize("url", [
        "https://gitlab.com/example-group/other/repo",
        "https://gitlab.com/example-group/skills-evil/repo",
        "https://gitlab.com/example-group/skills",
        "https://gitlab.com/someone-else/repo",
    ])
    def test_prefix_refuses_everything_else_on_whole_segments(self, uv, monkeypatch, url):
        monkeypatch.setenv("TRINITY_SKILLS_GITLAB_GROUPS", "example-group/skills")
        with pytest.raises(ValueError, match="outside the groups"):
            uv.validate_skills_library_url(url)

    def test_the_knob_never_narrows_github(self, uv, monkeypatch):
        monkeypatch.setenv("TRINITY_SKILLS_GITLAB_GROUPS", "example-group")
        assert uv.validate_skills_library_url("https://github.com/o/r") == "https://github.com/o/r"


class TestHostKind:

    @pytest.mark.parametrize("url,kind", [
        ("https://github.com/o/r", "github"),
        ("https://www.github.com/o/r", "github"),
        ("https://gitlab.com/g/r", "gitlab"),
        ("https://GITLAB.COM/g/r", "gitlab"),
        ("http://gitlab.com/g/r", None),
        ("https://gitlab.com:8443/g/r", None),
        ("https://gitlab.com.evil.example/g/r", None),
        ("https://evil.example/?x=gitlab.com", None),
        ("gitlab.com/g/r", None),
        ("https://[::1/", None),
        ("", None),
    ])
    def test_kind(self, uv, url, kind):
        assert uv.skills_library_host_kind(url) == kind


# =============================================================================
# Credential routing
# =============================================================================

class TestTokenRouting:

    @staticmethod
    def _svc():
        import services.skill_service as ss
        return ss.SkillService

    def test_gitlab_url_gets_the_gitlab_token_only(self):
        S = self._svc()
        url = S._normalized_url("https://gitlab.com/example-group/skills")
        assert S._auth_pat_for(url, GITHUB_TOKEN, GITLAB_TOKEN) == GITLAB_TOKEN

    def test_github_url_gets_the_github_pat_only(self):
        S = self._svc()
        url = S._normalized_url("owner/repo")
        assert S._auth_pat_for(url, GITHUB_TOKEN, GITLAB_TOKEN) == GITHUB_TOKEN

    def test_the_github_pat_never_reaches_gitlab(self):
        S = self._svc()
        url = S._normalized_url("https://gitlab.com/example-group/skills")
        assert S._auth_pat_for(url, GITHUB_TOKEN, None) == ""

    def test_the_gitlab_token_never_reaches_github(self):
        S = self._svc()
        url = S._normalized_url("https://github.com/o/r")
        assert S._auth_pat_for(url, None, GITLAB_TOKEN) == ""

    @pytest.mark.parametrize("url", [
        "https://gitlab.com.evil.example/g/r",
        "https://gitlab.example.com/g/r",
        "http://gitlab.com/g/r",
        "https://gitlab.com:8443/g/r",
        "https://evil.example/?x=gitlab.com",
    ])
    def test_no_token_for_any_other_host(self, url):
        S = self._svc()
        assert S._auth_pat_for(url, GITHUB_TOKEN, GITLAB_TOKEN) == ""

    def test_schemeless_gitlab_normalises_to_gitlab_not_github(self):
        S = self._svc()
        assert S._normalized_url("gitlab.com/example-group/skills") == "https://gitlab.com/example-group/skills"

    def test_username_pairs_with_the_host(self):
        S = self._svc()
        assert S._git_username_for("https://gitlab.com/g/r") == "oauth2"
        assert S._git_username_for("https://github.com/o/r") == "x-access-token"
        assert S._git_username_for("https://gitlab.com.evil.example/g/r") == "x-access-token"

    def test_clone_target_strips_a_stored_credential_when_sending_the_gitlab_token(self):
        S = self._svc()
        clone_url, sent = S._clone_target(
            S.__new__(S), "https://stale@gitlab.com/example-group/skills", GITHUB_TOKEN, GITLAB_TOKEN
        )
        assert sent == GITLAB_TOKEN
        assert clone_url == "https://gitlab.com/example-group/skills"

    def test_clone_target_two_arg_form_is_unchanged(self):
        S = self._svc()
        assert S._clone_target(S.__new__(S), "owner/repo", GITHUB_TOKEN) == (
            "https://github.com/owner/repo", GITHUB_TOKEN,
        )


class TestGitAuthEnv:

    def test_default_username_is_unchanged(self):
        from services.git_credential_helper import git_auth_env
        env = git_auth_env(GITHUB_TOKEN)
        b64 = env["GIT_CONFIG_VALUE_0"].split()[-1]
        assert base64.b64decode(b64).decode() == f"x-access-token:{GITHUB_TOKEN}"

    def test_gitlab_uses_oauth2(self):
        from services.git_credential_helper import git_auth_env
        env = git_auth_env(GITLAB_TOKEN, username="oauth2")
        assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
        b64 = env["GIT_CONFIG_VALUE_0"].split()[-1]
        assert base64.b64decode(b64).decode() == f"oauth2:{GITLAB_TOKEN}"
        # The raw token is never a plain env value either.
        assert all(GITLAB_TOKEN not in v for v in env.values())

    def test_no_token_no_env(self):
        from services.git_credential_helper import git_auth_env
        assert git_auth_env("", username="oauth2") == {}


class TestCloneDoesNotLeakTheToken:
    """Drives SkillSourceClone.sync with git stubbed at the subprocess seam."""

    def _clone(self, tmp_path):
        from services.skill_source_clone import SkillSourceClone
        return SkillSourceClone("src_9a1b2c3d", "https://gitlab.com/example-group/skills", "main", "branch", tmp_path)

    def test_token_only_in_env_never_argv_or_url(self, tmp_path, monkeypatch):
        import services.skill_source_clone as sc
        calls = []

        def fake_run(cmd, *a, **kw):
            calls.append((list(cmd), dict(kw.get("env") or {})))
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: repository not found")

        monkeypatch.setattr(sc.subprocess, "run", fake_run)
        out = self._clone(tmp_path).sync(
            "https://gitlab.com/example-group/skills", github_pat=GITLAB_TOKEN, git_username="oauth2",
        )
        assert out["success"] is False
        clone_calls = [c for c in calls if "clone" in c[0]]
        assert clone_calls, "the clone must have been attempted"
        argv, env = clone_calls[0]
        assert all(GITLAB_TOKEN not in part for part in argv)
        assert "https://gitlab.com/example-group/skills" in argv
        header = env.get("GIT_CONFIG_VALUE_0", "")
        assert base64.b64decode(header.split()[-1]).decode() == f"oauth2:{GITLAB_TOKEN}"

    def test_an_error_echoing_the_token_comes_back_masked(self, tmp_path, monkeypatch):
        import services.skill_source_clone as sc

        def fake_run(cmd, *a, **kw):
            return subprocess.CompletedProcess(cmd, 128, "", f"fatal: auth failed for token {GITLAB_TOKEN}")

        monkeypatch.setattr(sc.subprocess, "run", fake_run)
        out = self._clone(tmp_path).sync(
            "https://gitlab.com/example-group/skills", github_pat=GITLAB_TOKEN, git_username="oauth2",
        )
        assert out["success"] is False
        assert GITLAB_TOKEN not in out["error"]
        assert "***" in out["error"]

    def test_auth_is_cleared_after_sync(self, tmp_path, monkeypatch):
        import services.skill_source_clone as sc
        monkeypatch.setattr(
            sc.subprocess, "run",
            lambda cmd, *a, **kw: subprocess.CompletedProcess(cmd, 128, "", "x"),
        )
        clone = self._clone(tmp_path)
        clone.sync("https://gitlab.com/example-group/skills", github_pat=GITLAB_TOKEN, git_username="oauth2")
        assert clone._auth == {}


# =============================================================================
# Token format
# =============================================================================

class TestGitLabTokenFormat:

    @pytest.mark.parametrize("key", ["glpat-abcdefghijklmnop", "abcdefgh12345678", "gldt-ABCDEFGH_12"])
    def test_plausible_tokens_pass(self, key):
        from services.platform_keys_service import gitlab_token_error
        assert gitlab_token_error(key) is None

    @pytest.mark.parametrize("key", ["", "short", "glpat-has space", "glpat-tab\tx1234", "x" * 513, "glpat-ünïcode1"])
    def test_implausible_tokens_are_refused_without_echo(self, key):
        from services.platform_keys_service import gitlab_token_error
        err = gitlab_token_error(key)
        assert err
        if len(key) >= 8:
            assert key not in err


# =============================================================================
# Encrypted at rest (ent#435 policy)
# =============================================================================

@pytest.fixture
def secret_db():
    pytest.importorskip("sqlalchemy")
    pytest.importorskip("cryptography")
    from database import db
    from services.secret_settings import encrypted_key_for

    def purge():
        db.delete_setting("gitlab_pat")
        db.delete_setting(encrypted_key_for("gitlab_pat"))

    purge()
    yield db
    purge()


def _raw_write(key, value):
    from db.engine import get_engine, make_insert
    from db.tables import system_settings
    from utils.helpers import utc_now_iso

    now = utc_now_iso()
    stmt = (
        make_insert(system_settings)
        .values(key=key, value=value, updated_at=now)
        .on_conflict_do_update(index_elements=[system_settings.c.key], set_={"value": value, "updated_at": now})
    )
    with get_engine().begin() as conn:
        conn.execute(stmt)


class TestGitLabTokenEncryptedAtRest:

    def test_registered_as_a_secret_setting(self):
        from services.secret_settings import ENCRYPTED_SETTING_KEYS, SECRET_SETTING_KEYS
        assert "gitlab_pat" in SECRET_SETTING_KEYS
        assert "gitlab_pat_encrypted" in ENCRYPTED_SETTING_KEYS

    def test_cleartext_write_is_refused_at_the_sink(self, secret_db):
        from services.secret_settings import SecretSettingWriteError
        with pytest.raises(SecretSettingWriteError) as exc:
            secret_db.set_setting("gitlab_pat", GITLAB_TOKEN)
        assert "gitlab_pat_encrypted" in str(exc.value)
        assert GITLAB_TOKEN not in str(exc.value)
        assert secret_db.get_setting_value("gitlab_pat", None) is None

    def test_write_stores_an_envelope_under_the_renamed_key(self, secret_db):
        from services.secret_settings import looks_like_envelope
        from services.settings_service import settings_service, get_gitlab_pat
        settings_service.set_secret_setting("gitlab_pat", GITLAB_TOKEN)
        stored = secret_db.get_setting_value("gitlab_pat_encrypted", None)
        assert looks_like_envelope(stored)
        assert GITLAB_TOKEN not in stored
        assert secret_db.get_setting_value("gitlab_pat", None) is None
        assert get_gitlab_pat() == GITLAB_TOKEN

    def test_a_legacy_cleartext_row_is_migrated_on_read(self, secret_db):
        from services.settings_service import get_gitlab_pat
        _raw_write("gitlab_pat", GITLAB_TOKEN)
        assert get_gitlab_pat() == GITLAB_TOKEN
        assert secret_db.get_setting_value("gitlab_pat", None) is None
        assert secret_db.get_setting_value("gitlab_pat_encrypted", None)

    def test_env_fallback(self, secret_db, monkeypatch):
        from services.settings_service import get_gitlab_pat
        monkeypatch.setenv("GITLAB_PAT", "glpat-from-env-0000")
        assert get_gitlab_pat() == "glpat-from-env-0000"

    def test_clear_removes_it(self, secret_db):
        from services.settings_service import settings_service, get_gitlab_pat
        settings_service.set_secret_setting("gitlab_pat", GITLAB_TOKEN)
        assert settings_service.clear_secret_setting("gitlab_pat") is True
        assert get_gitlab_pat() == ""

    def test_github_and_gitlab_tokens_are_independent(self, secret_db):
        from services.settings_service import settings_service, get_gitlab_pat
        settings_service.set_secret_setting("gitlab_pat", GITLAB_TOKEN)
        assert settings_service.get_github_pat() != GITLAB_TOKEN
        assert get_gitlab_pat() == GITLAB_TOKEN

    def test_rotation_covers_it(self):
        spec = importlib.util.spec_from_file_location(
            "rotate_credential_key",
            Path(__file__).resolve().parents[2] / "scripts" / "deploy" / "rotate-credential-key.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert "gitlab_pat_encrypted" in mod._envelope_setting_keys()
