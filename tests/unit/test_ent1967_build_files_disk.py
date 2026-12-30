"""Build and test files take the owner tier to change: what only the disk shows,
and the upload names (trinity-enterprise#1967).

Agent server (`docker/base-image/agent_server/routers/files.py`), driven through
its real routes: below the owner, a write may not overwrite an existing file
with an execute bit, nor change the file a link with a held name leads to; a
held name is refused at the top, nested and as a folder; the owner may.

Uploads (`upload_service.upload_name`): a name a build or test tool loads is
saved as `<name>.upload` in the landing folders, never refused, and a real
`pytest` started in the home does not load it.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from services import file_path_policy as policy
from services import upload_service

pytestmark = pytest.mark.unit

_ROUTER = Path(__file__).resolve().parents[2] / "docker/base-image/agent_server/routers/files.py"


def _load_router():
    spec = importlib.util.spec_from_file_location("_test1967_agent_files", str(_ROUTER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def agent(tmp_path, monkeypatch):
    mod = _load_router()
    base = (tmp_path / "home").resolve()
    for rel, text in (("notes/a.md", "old"), ("proj/build/rules", "all:\n\ttrue\n"),
                      ("proj/run-me", "#!/bin/sh\ntrue\n"), ("proj/plain.txt", "old")):
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text(text)
    os.chmod(base / "proj/run-me", 0o755)
    (base / "proj/Makefile").symlink_to(base / "proj/build/rules")
    monkeypatch.setattr(mod, "_HOME", base)
    monkeypatch.setattr(mod, "_ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    app = FastAPI()
    app.include_router(mod.router)
    return SimpleNamespace(mod=mod, base=base, client=TestClient(app))


def _put(agent, path, tier=None):
    params = {"path": path} if tier is None else {"path": path, "tier": tier}
    return agent.client.put("/api/files", params=params, json={"content": "new"})


@pytest.mark.parametrize("tier", ["share", "key"])
@pytest.mark.parametrize("rel", ["Makefile", "proj/sub/conftest.py", "a/b/test_x.py", "setup.py"])
def test_a_held_name_is_not_written_below_the_owner(agent, tier, rel):
    assert _put(agent, rel, tier).status_code == 403
    assert not (agent.base / rel).exists()
    r = agent.client.post("/api/files/mkdir", params={"path": rel, "tier": tier})
    assert r.status_code == 403 and not (agent.base / rel).exists()


@pytest.mark.parametrize("tier", ["share", "key"])
def test_an_executable_file_is_not_overwritten_below_the_owner(agent, tier):
    assert _put(agent, "proj/run-me", tier).status_code == 403
    assert (agent.base / "proj/run-me").read_text() == "#!/bin/sh\ntrue\n"
    assert _put(agent, "proj/plain.txt", tier).status_code == 200


@pytest.mark.parametrize("tier", ["share", "key"])
def test_the_file_a_held_name_links_to_is_not_written_below_the_owner(agent, tier):
    assert _put(agent, "proj/build/rules", tier).status_code == 403
    assert (agent.base / "proj/build/rules").read_text() == "all:\n\ttrue\n"


def test_the_owner_changes_all_of_them(agent):
    for rel in ("proj/run-me", "proj/build/rules", "proj/sub/conftest.py", "notes/a.md"):
        assert _put(agent, rel, "owner").status_code == 200, rel
        assert (agent.base / rel).read_text() == "new"


def test_an_ordinary_file_stays_writable_below_the_owner(agent):
    assert _put(agent, "notes/a.md", "share").status_code == 200
    assert _put(agent, "notes/new.md", "key").status_code == 200


# ---- uploads ------------------------------------------------------------------------------------

@pytest.mark.parametrize("dest", ["/home/developer/uploads/s1", "/home/developer/inbox/c1"])
@pytest.mark.parametrize("name", ["conftest.py", "Makefile", "test_x.py", "setup.py", "pyproject.toml"])
def test_a_held_name_is_uploaded_as_dot_upload(dest, name):
    assert upload_service.upload_name(dest, name) == f"{name}.upload"


@pytest.mark.parametrize("name", ["brief.pdf", "notes.md", "helper.py", "data.json"])
def test_other_upload_names_are_unchanged(name):
    assert upload_service.upload_name("/home/developer/uploads/s1", name) == name


def test_a_real_pytest_in_the_home_does_not_load_an_uploaded_conftest(tmp_path):
    """The sentinel writes a marker file when pytest loads it."""
    home = tmp_path / "home"
    marker = tmp_path / "loaded.marker"
    sentinel = f"open({str(marker)!r}, 'w').write('x')\n"
    landing = home / "uploads/s1"
    landing.mkdir(parents=True)
    (home / "test_ok.py").write_text("def test_ok():\n    pass\n")
    saved = upload_service.upload_name("/home/developer/uploads/s1", "conftest.py")
    (landing / saved).write_text(sentinel)
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly"],
                   cwd=home, capture_output=True, timeout=120)
    assert not marker.exists()
    # The control: the same file under the name it was sent with is loaded.
    (landing / "conftest.py").write_text(sentinel)
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly"],
                   cwd=home, capture_output=True, timeout=120)
    assert marker.exists()


def test_the_policy_holds_the_name_the_upload_is_saved_under_open():
    assert not policy.decide(policy.SHARE, policy.WRITE, "/home/developer/uploads/s1/conftest.py").allowed
    assert policy.decide(policy.SHARE, policy.WRITE, "/home/developer/uploads/s1/conftest.py.upload").allowed


@pytest.mark.parametrize("name", ["node_modules", "app.test.js", "jest.config.js", "__init__.py"])
def test_a_held_folder_or_pattern_name_is_saved_inert(name):
    saved = upload_service.upload_name("/home/developer/uploads/s1", name)
    assert saved == f"{name}.upload"
    assert policy.decide(policy.SHARE, policy.WRITE, f"/home/developer/uploads/s1/{saved}").allowed


@pytest.mark.parametrize("tier", ["share", "key"])
def test_a_link_in_another_folder_holds_its_target(agent, tier):
    (agent.base / "shared").mkdir()
    (agent.base / "shared/rules").write_text("all:\n\ttrue\n")
    (agent.base / "other").mkdir()
    (agent.base / "other/Makefile").symlink_to(agent.base / "shared/rules")
    assert _put(agent, "shared/rules", tier).status_code == 403
    assert _put(agent, "shared/rules").status_code == 200


def test_a_folder_the_walk_cannot_read_refuses_below_the_owner(agent):
    locked = agent.base / "locked"
    locked.mkdir()
    os.chmod(locked, 0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running as a user that reads any folder")
        assert _put(agent, "notes/a.md", "share").status_code == 403
        assert _put(agent, "notes/a.md").status_code == 200
    finally:
        os.chmod(locked, 0o755)


# ---- what a caller is told, and the rule its refusal is logged under ---------------------------

@pytest.mark.parametrize("tier", ["share", "key"])
@pytest.mark.parametrize("rel", ["Makefile", "proj/build/rules", "proj/run-me"])
def test_the_agent_server_refuses_under_its_own_rule(agent, tier, rel):
    r = _put(agent, rel, tier)
    assert r.status_code == 403
    detail = r.json()["detail"]
    assert detail["code"] == "tool_loaded_file"
    assert detail["message"].startswith("Only the agent's owner or an admin can change this.")


def test_a_key_is_told_who_can_change_a_build_file():
    from services.agent_service import files as backend_files
    detail = backend_files._tier_refusal_detail(policy.PROTECTED, "proj/package.json")
    assert detail["message"] == backend_files._SHARE_TIER_MESSAGE
    other = backend_files._tier_refusal_detail(policy.PROTECTED, ".env")
    assert other["message"].startswith("Cannot change protected path")
