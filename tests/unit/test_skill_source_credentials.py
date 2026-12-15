"""Per-source credentials for skills-library sources (requirements/skills.md §21.1.7).

A team that cannot get a group-wide token usually holds per-project access
tokens or deploy tokens, each able to read one repository. One platform token
per host cannot serve them, so a source may carry its own credential: a token
and an optional basic-auth username. The properties pinned here:

* **Write-only.** No route returns the token or the username; a source says
  only `has_credential`. The token never reaches a log line, git's argv, the
  clone URL, or the checkout's `.git/config`.
* **Encrypted at rest** (Invariant #12): `skill_sources.credential_encrypted`
  holds an AES-256-GCM envelope, covered by the key-rotation sweep.
* **Precedence.** The source's own credential wins; else the platform token for
  that host; else anonymous. Username defaults per host (`x-access-token` for
  GitHub, `oauth2` for GitLab) unless the credential names one.
* **Bound to its host.** Repointing a source to another host clears its
  credential, and a credential is never sent to a host other than the one it
  was saved for.
* **Both migration tracks** add the column, with a single Alembic head.
"""

from __future__ import annotations

import base64
import importlib
import importlib.util
import json
import logging
import os
import re
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = str(_REPO / "src" / "backend")
while _BACKEND in sys.path:
    sys.path.remove(_BACKEND)
sys.path.insert(0, _BACKEND)

os.environ.setdefault("CREDENTIAL_ENCRYPTION_KEY", "ab" * 32)

pytestmark = pytest.mark.unit

TOKEN = "glpat-perproject-placeholder-0000"
DEPLOY_USER = "gitlab+deploy-token-4242"
GITHUB_PAT = "ghp_platform_placeholder_0000"
GITLAB_PAT = "glpat-platform-placeholder-0000"
GL_REPO = "https://gitlab.com/example-group/team/skills"
GH_REPO = "https://github.com/example-org/skills"


def _b64_header_user_token(env):
    value = (env or {}).get("GIT_CONFIG_VALUE_0", "")
    return base64.b64decode(value.split()[-1]).decode() if value else ""


@pytest.fixture(autouse=True)
def _real_modules_not_stubs(monkeypatch):
    """Evict import-time `sys.modules` stubs other files install (#1898)."""
    for name in (
        "utils.url_validation",
        "services.skill_service",
        "services.skill_source_clone",
        "routers.skills",
        "db.skill_sources",
    ):
        mod = sys.modules.get(name)
        if mod is not None and getattr(mod, "__file__", None) is None:
            monkeypatch.delitem(sys.modules, name, raising=False)
    yield


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    """The URL validator resolves the host; answer with a public address."""
    uv = importlib.import_module("utils.url_validation")
    monkeypatch.setattr(
        uv.socket, "getaddrinfo",
        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 0))],
    )
    monkeypatch.delenv("TRINITY_SKILLS_GITLAB_GROUPS", raising=False)


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "trinity.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path}")
    from db.schema import init_schema

    conn = sqlite3.connect(path)
    init_schema(conn.cursor(), conn)
    conn.commit()
    conn.close()

    import db.engine as engine_mod

    if hasattr(engine_mod.get_engine, "cache_clear"):
        engine_mod.get_engine.cache_clear()
    return path


@pytest.fixture
def ops(db_path):
    from db.skill_sources import SkillSourcesOperations

    return SkillSourcesOperations()


def _raw_credential_column(db_path, source_id):
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT credential_encrypted FROM skill_sources WHERE id = ?", (source_id,)
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


# =============================================================================
# DB layer: encrypted at rest, write-only model, host binding
# =============================================================================

class TestStorage:

    def test_create_stores_an_envelope_never_the_token(self, ops, db_path):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, DEPLOY_USER))
        raw = _raw_credential_column(db_path, src.id)
        assert raw and TOKEN not in raw and DEPLOY_USER not in raw
        envelope = json.loads(raw)
        assert envelope["algorithm"] == "AES-256-GCM"

    def test_the_model_says_has_credential_and_carries_no_secret(self, ops):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, DEPLOY_USER))
        assert src.has_credential is True
        dumped = src.model_dump_json()
        assert TOKEN not in dumped and DEPLOY_USER not in dumped
        assert "credential_encrypted" not in dumped
        listed = ops.list_sources()[0]
        assert listed.has_credential is True

    def test_a_source_without_one_says_so(self, ops):
        assert ops.create_source(name="plain", url=GH_REPO).has_credential is False

    def test_the_credential_reads_back_decrypted_with_its_host(self, ops):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, DEPLOY_USER))
        cred = ops.get_source_credential(src.id)
        assert cred == {"token": TOKEN, "username": DEPLOY_USER, "host": "gitlab.com"}

    def test_username_is_optional(self, ops):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, None))
        assert ops.get_source_credential(src.id)["username"] == ""

    def test_set_replace_and_clear(self, ops, db_path):
        src = ops.create_source(name="team", url=GL_REPO)
        assert ops.update_source(src.id, credential=(TOKEN, None)).has_credential is True
        ops.update_source(src.id, credential=("glpat-replacement-000000", DEPLOY_USER))
        assert ops.get_source_credential(src.id)["token"] == "glpat-replacement-000000"
        assert ops.update_source(src.id, credential=None).has_credential is False
        assert _raw_credential_column(db_path, src.id) is None
        assert ops.get_source_credential(src.id) is None

    def test_an_unrelated_edit_keeps_the_credential(self, ops):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, None))
        ops.update_source(src.id, name="renamed", ref="dev", priority=5)
        assert ops.get_source_credential(src.id)["token"] == TOKEN

    def test_repointing_within_the_same_host_keeps_it(self, ops):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, None))
        ops.update_source(src.id, url="https://gitlab.com/example-group/team/other-skills")
        assert ops.get_source_credential(src.id)["token"] == TOKEN

    def test_repointing_to_another_host_clears_it(self, ops, db_path):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, None))
        updated = ops.update_source(src.id, url=GH_REPO)
        assert updated.has_credential is False
        assert _raw_credential_column(db_path, src.id) is None

    def test_a_new_credential_given_with_the_host_change_is_kept(self, ops):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, None))
        ops.update_source(src.id, url=GH_REPO, credential=("ghp_perrepo_placeholder_00", None))
        cred = ops.get_source_credential(src.id)
        assert cred["token"] == "ghp_perrepo_placeholder_00"
        assert cred["host"] == "github.com"

    def test_delete_takes_the_credential_with_the_row(self, ops, db_path):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, None))
        assert ops.delete_source(src.id) is True
        assert _raw_credential_column(db_path, src.id) is None
        assert ops.get_source_credential(src.id) is None

    def test_an_unreadable_envelope_reads_as_none_not_a_raise(self, ops, db_path):
        src = ops.create_source(name="team", url=GL_REPO)
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE skill_sources SET credential_encrypted = ? WHERE id = ?", ("not-an-envelope", src.id))
        conn.commit()
        conn.close()
        assert ops.get_source_credential(src.id) is None


# =============================================================================
# Resolution and routing
# =============================================================================

class TestResolution:

    @staticmethod
    def _svc():
        import services.skill_service as ss
        return ss.SkillService.__new__(ss.SkillService)

    def test_the_source_credential_wins_over_the_platform_token(self):
        s = self._svc()
        cred = {"token": TOKEN, "username": "", "host": "gitlab.com"}
        assert s._source_auth(GL_REPO, GITHUB_PAT, GITLAB_PAT, cred) == (GL_REPO, TOKEN, "oauth2")

    def test_a_named_username_is_used(self):
        s = self._svc()
        cred = {"token": TOKEN, "username": DEPLOY_USER, "host": "gitlab.com"}
        assert s._source_auth(GL_REPO, None, GITLAB_PAT, cred)[1:] == (TOKEN, DEPLOY_USER)

    def test_github_default_username(self):
        s = self._svc()
        cred = {"token": "ghp_perrepo_placeholder_00", "username": "", "host": "github.com"}
        assert s._source_auth(GH_REPO, GITHUB_PAT, None, cred)[1:] == (
            "ghp_perrepo_placeholder_00", "x-access-token",
        )

    def test_no_source_credential_falls_back_to_the_platform_token(self):
        s = self._svc()
        assert s._source_auth(GL_REPO, GITHUB_PAT, GITLAB_PAT, None)[1:] == (GITLAB_PAT, "oauth2")
        assert s._source_auth(GH_REPO, GITHUB_PAT, GITLAB_PAT, None)[1:] == (GITHUB_PAT, "x-access-token")

    def test_neither_is_anonymous(self):
        s = self._svc()
        assert s._source_auth(GL_REPO, None, None, None)[1] == ""

    def test_a_credential_saved_for_another_host_is_never_sent(self):
        s = self._svc()
        stale = {"token": TOKEN, "username": DEPLOY_USER, "host": "gitlab.com"}
        _, sent, user = s._source_auth(GH_REPO, GITHUB_PAT, None, stale)
        assert sent == GITHUB_PAT and user == "x-access-token"
        assert s._source_auth(GH_REPO, None, None, stale)[1] == ""

    def test_the_url_never_carries_a_credential_when_one_is_sent(self):
        s = self._svc()
        cred = {"token": TOKEN, "username": "", "host": "gitlab.com"}
        clone_url, _, _ = s._source_auth(
            "https://stale@gitlab.com/example-group/team/skills", None, None, cred,
        )
        assert clone_url == GL_REPO

    def test_clone_target_is_unchanged(self):
        s = self._svc()
        assert s._clone_target(GH_REPO, GITHUB_PAT) == (GH_REPO, GITHUB_PAT)


class _SyncFacade:
    def __init__(self, ops):
        self._ops = ops

    def list_skill_sources(self, enabled_only=False):
        return self._ops.list_sources(enabled_only)

    def get_skill_source(self, source_id):
        return self._ops.get_source(source_id)

    def get_skill_source_credential(self, source_id):
        return self._ops.get_source_credential(source_id)

    def record_skill_source_sync(self, source_id, **kw):
        return self._ops.record_sync(source_id, **kw)

    def get_setting_value(self, key, default=None):
        return default


class TestSyncCarriesTheSourceCredential:
    """Drives the real sync path with git stubbed at the subprocess seam."""

    def _run(self, monkeypatch, tmp_path, ops, stderr="fatal: repository not found"):
        import services.skill_service as ss
        import services.skill_source_clone as sc

        calls = []

        def fake_run(cmd, *a, **kw):
            calls.append((list(cmd), dict(kw.get("env") or {})))
            return subprocess.CompletedProcess(cmd, 128, "", stderr)

        monkeypatch.setattr(sc.subprocess, "run", fake_run)
        monkeypatch.setattr(ss, "db", _SyncFacade(ops))
        monkeypatch.setattr(ss, "get_github_pat", lambda: GITHUB_PAT)
        monkeypatch.setattr(ss, "get_gitlab_pat", lambda: GITLAB_PAT)
        svc = ss.SkillService.__new__(ss.SkillService)
        svc.library_root = tmp_path / "lib"
        svc._list_cache = (None, [])
        svc._last_sync = None
        svc._last_commit_sha = None
        monkeypatch.setattr(svc, "_reclaim_orphan_checkouts", lambda: [])
        monkeypatch.setattr(svc, "_persist_sync_status", lambda *a, **k: None)
        monkeypatch.setattr(svc, "list_skills", lambda: [])
        result = svc._sync_sources_locked(ops.list_sources(enabled_only=True))
        return result, calls

    def test_token_rides_the_env_header_never_argv(self, monkeypatch, tmp_path, ops):
        ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, DEPLOY_USER))
        _, calls = self._run(monkeypatch, tmp_path, ops)
        clone = [c for c in calls if "clone" in c[0]]
        assert clone, "the clone must have been attempted"
        argv, env = clone[0]
        assert all(TOKEN not in part and DEPLOY_USER not in part for part in argv)
        assert GL_REPO in argv
        assert _b64_header_user_token(env) == f"{DEPLOY_USER}:{TOKEN}"
        for cmd, _ in calls:
            # No git invocation ever writes the token into config (argv is the
            # only way `git config`/`remote set-url` could receive it).
            assert all(TOKEN not in part for part in cmd)

    def test_the_platform_token_is_used_by_a_source_without_one(self, monkeypatch, tmp_path, ops):
        ops.create_source(name="team", url=GL_REPO)
        _, calls = self._run(monkeypatch, tmp_path, ops)
        env = [c for c in calls if "clone" in c[0]][0][1]
        assert _b64_header_user_token(env) == f"oauth2:{GITLAB_PAT}"

    def test_an_error_echoing_the_token_is_masked_in_result_and_row(self, monkeypatch, tmp_path, ops):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, None))
        result, _ = self._run(monkeypatch, tmp_path, ops, stderr=f"fatal: bad token {TOKEN}")
        assert TOKEN not in json.dumps(result, default=str)
        assert TOKEN not in (ops.get_source(src.id).last_error or "")

    def test_nothing_is_logged_with_the_token(self, monkeypatch, tmp_path, ops, caplog):
        caplog.set_level(logging.DEBUG)
        ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, DEPLOY_USER))
        self._run(monkeypatch, tmp_path, ops, stderr=f"fatal: bad token {TOKEN}")
        assert TOKEN not in caplog.text


# =============================================================================
# Routes: write-only, validated without echo, audited without the value
# =============================================================================

class _RouteFacade(_SyncFacade):
    def create_skill_source(self, **kwargs):
        return self._ops.create_source(**kwargs)

    def update_skill_source(self, source_id, **fields):
        return self._ops.update_source(source_id, **fields)

    def delete_skill_source(self, source_id):
        return self._ops.delete_source(source_id)


@pytest.fixture
def client(monkeypatch, ops):
    try:
        from fastapi import FastAPI
        from fastapi.exceptions import RequestValidationError
        from fastapi.testclient import TestClient
        from routers import skills as skills_router
        import services.skill_service as ss
        from error_handlers import validation_error_without_input
        from models import User
    except ImportError:  # pragma: no cover
        pytest.skip("backend venv required")

    facade = _RouteFacade(ops)
    monkeypatch.setattr(skills_router, "db", facade)
    monkeypatch.setattr(ss, "db", facade)
    import db.skill_sources as live_sources

    monkeypatch.setattr(skills_router, "DuplicateSkillSource", live_sources.DuplicateSkillSource)
    monkeypatch.setattr(skills_router, "DefaultSourceExists", live_sources.DefaultSourceExists)
    audits = []

    async def _audit(_request, _actor, action, source_id, details):
        audits.append((action, source_id, details))

    monkeypatch.setattr(skills_router, "_audit_source", _audit)
    user = User(id=1, username="admin", role="admin")
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, validation_error_without_input)
    app.include_router(skills_router.router)
    app.dependency_overrides[skills_router.get_current_user] = lambda: user
    app.dependency_overrides[skills_router.require_admin] = lambda: user
    c = TestClient(app)
    c.audits = audits
    return c


class TestRoutes:

    def test_create_with_a_credential_never_returns_it(self, client, ops):
        resp = client.post("/api/skills/sources", json={
            "name": "team", "url": GL_REPO,
            "credential_token": TOKEN, "credential_username": DEPLOY_USER,
        })
        assert resp.status_code == 201, resp.text
        assert resp.json()["has_credential"] is True
        assert TOKEN not in resp.text and DEPLOY_USER not in resp.text
        assert ops.get_source_credential(resp.json()["id"])["username"] == DEPLOY_USER

    def test_the_list_says_has_credential_only(self, client, ops):
        ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, DEPLOY_USER))
        ops.create_source(name="plain", url=GH_REPO)
        resp = client.get("/api/skills/sources")
        assert resp.status_code == 200, resp.text
        flags = {s["name"]: s["has_credential"] for s in resp.json()["sources"]}
        assert flags == {"team": True, "plain": False}
        assert TOKEN not in resp.text and DEPLOY_USER not in resp.text

    def test_put_sets_and_clears(self, client, ops):
        src = ops.create_source(name="team", url=GL_REPO)
        resp = client.put(f"/api/skills/sources/{src.id}", json={"credential_token": TOKEN})
        assert resp.status_code == 200, resp.text
        assert resp.json()["has_credential"] is True and TOKEN not in resp.text
        resp = client.put(f"/api/skills/sources/{src.id}", json={"clear_credential": True})
        assert resp.status_code == 200, resp.text
        assert resp.json()["has_credential"] is False
        assert ops.get_source_credential(src.id) is None

    def test_put_repointing_to_another_host_clears(self, client, ops):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, None))
        resp = client.put(f"/api/skills/sources/{src.id}", json={"url": GH_REPO})
        assert resp.status_code == 200, resp.text
        assert resp.json()["has_credential"] is False
        actions = [a for a in client.audits if a[0] == "skill_source_update"]
        assert actions[-1][2]["credential"] == "cleared_host_changed"

    def test_apply_sets_a_credential_on_create_and_on_an_existing_row(self, client, ops):
        resp = client.post("/api/skills/sources/apply", json={"url": GL_REPO, "credential_token": TOKEN})
        assert resp.status_code == 201, resp.text
        assert resp.json()["source"]["has_credential"] is True
        assert TOKEN not in resp.text
        resp = client.post("/api/skills/sources/apply", json={
            "url": GL_REPO, "credential_token": "glpat-rotated-placeholder-00",
        })
        assert resp.status_code == 200, resp.text
        assert resp.json()["action"] == "updated"
        assert ops.get_source_credential(resp.json()["source"]["id"])["token"] == "glpat-rotated-placeholder-00"

    def test_apply_without_credential_fields_leaves_it_alone(self, client, ops):
        src = ops.create_source(name="team", url=GL_REPO, credential=(TOKEN, None))
        resp = client.post("/api/skills/sources/apply", json={"url": GL_REPO})
        assert resp.json()["action"] == "unchanged"
        assert ops.get_source_credential(src.id)["token"] == TOKEN

    @pytest.mark.parametrize("body", [
        {"credential_username": DEPLOY_USER},
        {"credential_token": TOKEN, "clear_credential": True},
    ])
    def test_contradictory_bodies_are_refused(self, client, ops, body):
        src = ops.create_source(name="team", url=GL_REPO)
        resp = client.put(f"/api/skills/sources/{src.id}", json=body)
        assert resp.status_code == 422, resp.text
        assert TOKEN not in resp.text
        assert ops.get_source_credential(src.id) is None

    @pytest.mark.parametrize("bad", ["glpat-has space-0000", "glpat-line\nbreak-0000", "short"])
    def test_an_unusable_token_is_refused_without_echo(self, client, ops, bad):
        resp = client.post("/api/skills/sources", json={"name": "t", "url": GL_REPO, "credential_token": bad})
        assert resp.status_code == 422, resp.text
        assert bad not in resp.text
        assert ops.list_sources() == []

    @pytest.mark.parametrize("bad", ["has:colon", "has space", ""])
    def test_an_unusable_username_is_refused(self, client, bad):
        resp = client.post("/api/skills/sources", json={
            "name": "t", "url": GL_REPO, "credential_token": TOKEN, "credential_username": bad,
        })
        assert resp.status_code == 422, resp.text
        assert TOKEN not in resp.text

    def test_audit_rows_name_the_action_never_the_value(self, client, ops):
        r = client.post("/api/skills/sources", json={"name": "team", "url": GL_REPO, "credential_token": TOKEN})
        sid = r.json()["id"]
        client.put(f"/api/skills/sources/{sid}", json={"credential_token": "glpat-rotated-placeholder-00"})
        client.put(f"/api/skills/sources/{sid}", json={"clear_credential": True})
        text = json.dumps(client.audits)
        assert TOKEN not in text and "glpat-rotated-placeholder-00" not in text
        assert [a[2].get("credential") for a in client.audits] == ["set", "set", "cleared"]

    def test_request_models_mask_the_token_in_their_repr(self):
        from models import SkillSourceCreate, SkillSourceUpdate, SkillSourceApply
        for model in (
            SkillSourceCreate(name="t", url=GL_REPO, credential_token=TOKEN),
            SkillSourceUpdate(credential_token=TOKEN),
            SkillSourceApply(url=GL_REPO, credential_token=TOKEN),
        ):
            assert TOKEN not in repr(model) and TOKEN not in str(model)


# =============================================================================
# Schema: both migration tracks, DDL, rotation, invariant list
# =============================================================================

class TestSchema:

    def test_fresh_schema_has_the_column(self, db_path):
        conn = sqlite3.connect(db_path)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(skill_sources)")}
        conn.close()
        assert "credential_encrypted" in cols

    def test_tables_metadata_has_the_column(self):
        from db.tables import skill_sources
        assert "credential_encrypted" in skill_sources.c

    def test_sqlite_migration_adds_it_to_an_existing_table(self, tmp_path):
        import db.migrations as m

        conn = sqlite3.connect(tmp_path / "old.db")
        conn.execute(
            "CREATE TABLE skill_sources (id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL)"
        )
        conn.commit()
        m._migrate_skill_sources_credential(conn.cursor(), conn)
        m._migrate_skill_sources_credential(conn.cursor(), conn)  # idempotent
        cols = {r[1] for r in conn.execute("PRAGMA table_info(skill_sources)")}
        conn.close()
        assert "credential_encrypted" in cols
        assert ("skill_sources_credential", m._migrate_skill_sources_credential) in m.MIGRATIONS

    def test_alembic_revision_chains_onto_the_previous_head(self):
        versions = _REPO / "src" / "backend" / "migrations" / "versions"
        files = list(versions.glob("*_skill_sources_credential.py"))
        assert len(files) == 1
        text = files[0].read_text()
        assert 'revision = "0128_skill_sources_credential"' in text
        assert 'down_revision = "0127_operator_queue_raise_history"' in text
        assert "ADD COLUMN IF NOT EXISTS credential_encrypted TEXT" in text

    def test_alembic_has_a_single_head(self):
        out = subprocess.run(
            [sys.executable, str(_REPO / "scripts" / "ci" / "check_alembic_heads.py"),
             str(_REPO / "src" / "backend" / "migrations" / "versions")],
            capture_output=True, text=True,
        )
        assert out.returncode == 0, out.stdout + out.stderr

    def test_rotation_covers_the_column(self):
        spec = importlib.util.spec_from_file_location(
            "rotate_credential_key", _REPO / "scripts" / "deploy" / "rotate-credential-key.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert ("skill_sources", "id", "credential_encrypted") in mod.ENCRYPTED_COLUMNS

    def test_invariant_12_lists_the_column(self):
        text = (_REPO / "docs" / "memory" / "architecture.md").read_text()
        invariant = re.search(r"12\. \*\*Credentials:.*?(?=\n13\. )", text, re.S).group(0)
        assert "skill_sources.credential_encrypted" in invariant
