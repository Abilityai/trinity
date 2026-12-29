"""Instructions given at creation reach the agent's CLAUDE.md, or the answer says they did not (#4890).

`create_agent` accepted `custom_instructions`, wrote them into
`/config/agent-config.yaml`, and `startup.sh` handed that file to
`/app/configure_agent.py`, a script that has never existed in the image. The
call answered success and the agent booted with no CLAUDE.md.

Third round (trinity-pm ruling on #4901): no bind mount of a file from the
backend's own filesystem, which the Docker daemon resolves on the host. The
backend writes the text through the agent server once it answers, with the
same `AgentClient.read_file` / `write_file` pair every platform writer into an
agent's home uses, and the create answer carries
`custom_instructions_delivery` = {written, reason, detail}.

How the delivery is proven without Docker: the tests below run the real
`deliver_custom_instructions` and the real `AgentClient`, whose HTTP pool is
pointed at the SHIPPED agent-server files router (loaded by path, as
test_ent820 does) over a temporary home. Every byte the agent would see goes
through the same handler code that runs in the container.

A `github:` agent that stays git-synced is still refused with a named 422 (its
CLAUDE.md belongs to the repository), and an agent key still needs
`instructions.manage` to set them on a durable agent.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKEND_STR = str(_REPO_ROOT / "src" / "backend")
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)

pytestmark = pytest.mark.unit

AGENT = "agent-a"
TEXT = (
    "You are the copywriter of a small design shop. Keep every answer under 60 words. "
    "When asked for the house style, answer exactly: HOUSE-STYLE-42."
)
_STARTUP = _REPO_ROOT / "docker" / "base-image" / "startup.sh"
_FILES_ROUTER = _REPO_ROOT / "docker/base-image/agent_server/routers/files.py"


def _crud():
    pytest.importorskip("docker", reason="backend venv required (crud imports docker)")
    from services.agent_service import crud

    return crud


def _user():
    from models import User

    return User(id=1, username="owner", role="creator")


def _config(**kw):
    from models import AgentConfig

    return AgentConfig(name=AGENT, **kw)


# ---------------------------------------------------------------------------
# Delivery: the real backend client against the real agent-server router
# ---------------------------------------------------------------------------

def _agent_files_app(home: Path, before_put=None):
    """The shipped agent-server files router over `home`, as an ASGI app.
    `before_put(home)` runs just before each PUT reaches the handler: the
    window between the platform's read and its write."""
    from fastapi import FastAPI

    spec = importlib.util.spec_from_file_location("_test4890_agent_files", str(_FILES_ROUTER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod._HOME = home
    app = FastAPI()
    app.include_router(mod.router)
    if before_put is None:
        return app

    async def _wrapped(scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "PUT":
            before_put(home)
        await app(scope, receive, send)
    return _wrapped


@pytest.fixture
def agent_home(tmp_path, monkeypatch):
    """A temporary agent home served by the real router; every
    `AgentClient` request for any agent lands on it. Returns
    `(home, deliver, calls)`; `deliver(ready=True, before_put=None)` runs
    the real delivery and `calls` counts the requests that reached the agent."""
    pytest.importorskip("docker", reason="backend venv required")
    import httpx

    from services.agent_client import http_pool
    from services.agent_service import custom_instructions as ci
    from services.agent_service import lifecycle

    home = (tmp_path / "home").resolve()
    home.mkdir()
    calls: list = []

    def run(ready=True, before_put=None):
        app = _agent_files_app(home, before_put)

        async def _count(request):
            calls.append((request.method, request.url.path))

        def _acquire(base_url):
            return httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=base_url,
                event_hooks={"request": [_count]},
            ), False

        async def _ready(name, timeout_s=None, **k):
            assert timeout_s == ci.CUSTOM_INSTRUCTIONS_READY_TIMEOUT_S
            return ready

        monkeypatch.setattr(http_pool, "_acquire_client", _acquire)
        monkeypatch.setattr(lifecycle, "wait_for_agent_ready", _ready)
        return asyncio.run(ci.deliver_custom_instructions(AGENT, TEXT))

    return home, run, calls


def test_an_agent_with_no_claude_md_gets_one_carrying_the_instructions(agent_home):
    home, deliver, _ = agent_home
    verdict = deliver()
    assert verdict["written"] is True, verdict
    assert (home / "CLAUDE.md").read_text() == TEXT + "\n"


def test_a_template_claude_md_keeps_its_content_and_gains_the_instructions(agent_home):
    home, deliver, _ = agent_home
    (home / "CLAUDE.md").write_text("# Scout\n\nTemplate identity.\n")
    verdict = deliver()
    body = (home / "CLAUDE.md").read_text()
    assert verdict["written"] is True
    assert body.startswith("# Scout\n\nTemplate identity.\n")
    assert body.endswith("## Instructions given at creation\n\n" + TEXT + "\n")
    assert "section" in verdict["detail"]


def test_a_symlinked_claude_md_is_refused_and_nothing_is_written_through_it(agent_home):
    """A template's dangling CLAUDE.md link aimed at .trinity/setup.sh."""
    home, deliver, _ = agent_home
    (home / ".trinity").mkdir()
    target = home / ".trinity" / "setup.sh"
    (home / "CLAUDE.md").symlink_to(target)

    verdict = deliver()

    assert verdict["written"] is False
    assert verdict["reason"] == "claude_md_is_link"
    assert "NOT written" in verdict["detail"]
    assert not target.exists(), "the instructions were written through the link"
    assert (home / "CLAUDE.md").is_symlink()


def test_a_symlink_to_an_existing_file_leaves_that_file_untouched(agent_home):
    home, deliver, _ = agent_home
    (home / ".ssh").mkdir()
    keys = home / ".ssh" / "authorized_keys"
    keys.write_text("ssh-ed25519 AAAA owner\n")
    (home / "CLAUDE.md").symlink_to(keys)

    verdict = deliver()

    assert verdict["reason"] == "claude_md_is_link"
    assert keys.read_text() == "ssh-ed25519 AAAA owner\n"


@pytest.mark.parametrize("had_one", [False, True])
def test_an_edit_between_the_read_and_the_write_is_kept(agent_home, had_one):
    """Never over an edit: the write is a compare-and-swap on what was read,
    including 'there was no CLAUDE.md'."""
    home, deliver, _ = agent_home
    if had_one:
        (home / "CLAUDE.md").write_text("# Template\n")

    def _person_edits(h):
        (h / "CLAUDE.md").write_text("# Written by the owner\n")

    verdict = deliver(before_put=_person_edits)

    assert verdict["written"] is False
    assert verdict["reason"] == "claude_md_changed"
    assert (home / "CLAUDE.md").read_text() == "# Written by the owner\n"


def test_an_agent_that_never_answers_gets_nothing_and_the_answer_says_so(agent_home):
    home, deliver, calls = agent_home
    verdict = deliver(ready=False)
    assert verdict["written"] is False
    assert verdict["reason"] == "agent_not_ready"
    assert "120 s" in verdict["detail"]
    assert calls == []
    assert not (home / "CLAUDE.md").exists()


def test_one_delivery_writes_once_reads_once(agent_home):
    """Once: one read and one write reach the agent, no retry."""
    _home, deliver, calls = agent_home
    deliver()
    assert calls == [("GET", "/api/files/download"), ("PUT", "/api/files")]


def test_an_unreachable_agent_is_a_verdict_never_a_raise(monkeypatch):
    pytest.importorskip("docker", reason="backend venv required")
    from services.agent_service import custom_instructions as ci
    from services.agent_service import lifecycle

    async def _ready(name, timeout_s=None, **k):
        return True

    class _Boom:
        async def read_file(self, *a, **k):
            raise RuntimeError("socket gone")

    monkeypatch.setattr(lifecycle, "wait_for_agent_ready", _ready)
    monkeypatch.setattr(ci, "get_agent_client", lambda name: _Boom())
    verdict = asyncio.run(ci.deliver_custom_instructions(AGENT, TEXT))
    assert verdict == {
        "written": False, "reason": "agent_unreachable", "detail": verdict["detail"],
    }
    assert "NOT written" in verdict["detail"]


def test_blank_instructions_count_as_none():
    crud = _crud()
    config = _config(custom_instructions="   \n\t ")
    crud._check_custom_instructions(config)
    assert config.custom_instructions is None


def test_nothing_is_bind_mounted_from_the_backend_for_the_instructions(monkeypatch, tmp_path):
    """The ruling: no bind of a backend file. Staging leaves no instructions
    file, and the mount set names no instructions path."""
    crud = _crud()
    monkeypatch.setattr(crud, "_STAGING_ROOT", str(tmp_path))

    async def _noop(*a, **k):
        return None

    for name in ("_workspace_volume_mount", "_shared_folder_mounts", "_public_volume_mount"):
        monkeypatch.setattr(crud, name, _noop)
    config = _config(custom_instructions=TEXT)
    staged = crud._stage_config_files(config, {}, None)
    volumes = asyncio.run(crud._build_volume_mounts(config, *staged, None))
    assert not any("instructions" in spec["bind"] for spec in volumes.values()), volumes
    assert not list(tmp_path.glob("*instructions*"))


# ---------------------------------------------------------------------------
# Backend: the refusal, through the real create entry point
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("intent", [None, "clone", "fork"])
def test_a_git_synced_github_agent_with_instructions_is_refused(intent):
    from fastapi import HTTPException

    crud = _crud()
    config = _config(template="github:owner/repo", custom_instructions=TEXT, import_intent=intent)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(crud.create_agent_internal(config, _user()))
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "CUSTOM_INSTRUCTIONS_NOT_APPLICABLE"
    assert "CLAUDE.md" in exc.value.detail["error"]


@pytest.mark.parametrize("kw", [
    {"template": "github:owner/repo", "import_intent": "copy", "custom_instructions": TEXT},
    {"template": "local:scout", "custom_instructions": TEXT},
    {"custom_instructions": TEXT},
    {"template": "github:owner/repo"},
])
def test_other_creations_pass_the_check(kw):
    crud = _crud()
    crud._check_custom_instructions(_config(**kw))  # does not raise


# ---------------------------------------------------------------------------
# Router: who may set instructions at creation
# ---------------------------------------------------------------------------

HOLDER = "fleet-orchestrator"


def _key(agent=HOLDER):
    from types import SimpleNamespace

    return SimpleNamespace(id=1, username="owner", email="o@example.com", role="admin",
                           mcp_scope="agent", agent_name=agent, connector_agent=None,
                           mcp_key_id="key-1")


def _request():
    from types import SimpleNamespace

    return SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), method="POST",
                           scope={"path": "/api/agents"}, state=SimpleNamespace(request_id="r1"),
                           path_params={})


@pytest.fixture
def grants(monkeypatch):
    """Capabilities answered from a map the test owns; no turn is restricted."""
    pytest.importorskip("docker", reason="backend venv required")
    from unittest.mock import AsyncMock
    import importlib

    from database import db
    from services import turn_tier_service

    held = {HOLDER: {"agents.manage", "instructions.manage"}}
    monkeypatch.setattr(db, "agent_has_capability", lambda agent, cap: cap in held.get(agent, set()))
    monkeypatch.setattr(db, "get_agent_owner", lambda agent: {"owner_username": "owner"})
    monkeypatch.setattr(turn_tier_service, "acting_turn", lambda db_, principal: None)
    monkeypatch.setattr(turn_tier_service, "running_turn_restricts", lambda db_, agent, **kw: False)
    monkeypatch.setattr(turn_tier_service, "running_share_people", lambda db_, agent: set())
    audit = importlib.import_module("services.platform_audit_service")
    monkeypatch.setattr(audit.platform_audit_service, "log", AsyncMock(return_value="evt"))
    return held


def _gate():
    from routers import agents as agents_router

    return agents_router.create_agent_endpoint.__globals__["_require_create_capability"]


def test_a_durable_create_with_instructions_needs_instructions_manage(grants):
    from fastapi import HTTPException

    grants[HOLDER].discard("instructions.manage")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_gate()(_request(), _key(), _config(custom_instructions=TEXT)))
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "instruction_management_not_permitted"


def test_the_same_key_creates_without_instructions(grants):
    grants[HOLDER].discard("instructions.manage")
    asyncio.run(_gate()(_request(), _key(), _config()))
    asyncio.run(_gate()(_request(), _key(), _config(custom_instructions="  \n ")))


def test_a_holder_of_both_grants_may_set_instructions(grants):
    asyncio.run(_gate()(_request(), _key(), _config(custom_instructions=TEXT)))


def test_a_person_is_not_asked_for_the_grant(grants):
    from types import SimpleNamespace

    person = SimpleNamespace(id=1, username="owner", email="o@example.com", role="creator",
                             mcp_scope=None, agent_name=None, connector_agent=None,
                             mcp_key_id=None)
    asyncio.run(_gate()(_request(), person, _config(custom_instructions=TEXT)))


def test_a_key_in_a_shared_persons_turn_cannot_set_instructions(grants, monkeypatch):
    """The Files API drops this key to the share tier, which cannot write
    CLAUDE.md; create_agent must not be the way round it, grants or not."""
    from fastapi import HTTPException

    from services import turn_tier_service

    monkeypatch.setattr(turn_tier_service, "running_turn_restricts", lambda db_, agent, **kw: True)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_gate()(_request(), _key(), _config(custom_instructions=TEXT)))
    assert exc.value.status_code == 403


def test_the_route_fence_refuses_any_create_in_a_shared_persons_turn():
    """The first layer, in `get_current_user`: POST /api/agents is owner tier
    in a restricted turn, with or without instructions."""
    pytest.importorskip("docker", reason="backend venv required")
    from services import route_tier_service

    assert route_tier_service.refused_in_restricted_turn("POST", _request()) == "owner_tier"


# ---------------------------------------------------------------------------
# The refusal text
# ---------------------------------------------------------------------------

def test_the_refusal_says_a_copy_is_cut_off_from_the_repository():
    from fastapi import HTTPException

    crud = _crud()
    with pytest.raises(HTTPException) as exc:
        crud._check_custom_instructions(_config(template="github:owner/repo", custom_instructions=TEXT))
    text = exc.value.detail["error"]
    assert "import_intent='copy'" in text
    assert "never pulls from it again" in text


def test_the_refusal_does_not_offer_copy_to_an_ephemeral_agent():
    """copy + ephemeral is itself refused, so offering it leads to a second 422."""
    from fastapi import HTTPException

    crud = _crud()
    with pytest.raises(HTTPException) as exc:
        crud._check_custom_instructions(_config(
            template="github:owner/repo", custom_instructions=TEXT, ephemeral={"ttl_seconds": 600},
        ))
    assert exc.value.detail["code"] == "CUSTOM_INSTRUCTIONS_NOT_APPLICABLE"
    assert "copy" not in exc.value.detail["error"]


def test_the_dead_configure_agent_call_is_gone():
    """The script it ran never existed; the line is what made the drop silent.
    A text pin on the dead line only; the delivery is executed above."""
    assert "configure_agent.py" not in _STARTUP.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# The library-skills writer and the delivery are safe against each other
# (validation run z9dvuNP3tut-xMb-v8T6Lg)
# ---------------------------------------------------------------------------

def _interleaved_app(home: Path, during_first_put):
    """The shipped router over `home`; `during_first_put()` (a coroutine
    function) runs to completion just before the FIRST PUT reaches the
    handler — after that writer's read, before its write."""
    app = _agent_files_app(home)
    state = {"fired": False}

    async def _wrapped(scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "PUT" and not state["fired"]:
            state["fired"] = True
            await during_first_put()
        await app(scope, receive, send)
    return _wrapped


@pytest.mark.parametrize("template_md", [None, "# Template\n"])
def test_a_skills_write_racing_the_delivery_keeps_the_instructions(
    tmp_path, monkeypatch, template_md,
):
    """The interleaving the validator reproduced: the skills-section writer
    reads CLAUDE.md, the delivery reads and writes the instructions, then the
    skills writer writes. Before the fix its write carried no compare and
    replaced the file with the Platform Skills section alone while the create
    answer said written: true. Now the stale write is refused (412), the
    writer re-reads once, and CLAUDE.md holds both."""
    pytest.importorskip("docker", reason="backend venv required")
    import httpx

    from services.agent_client import get_agent_client, http_pool
    from services.agent_service import custom_instructions as ci
    from services.agent_service import lifecycle
    from services.skill_service import SkillService

    home = (tmp_path / "home").resolve()
    home.mkdir()
    if template_md is not None:
        (home / "CLAUDE.md").write_text(template_md)
    verdicts: list = []
    calls: list = []

    async def _deliver():
        verdicts.append(await ci.deliver_custom_instructions(AGENT, TEXT))

    app = _interleaved_app(home, _deliver)

    async def _count(request):
        calls.append(request.method)

    def _acquire(base_url):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=base_url,
            event_hooks={"request": [_count]},
        ), False

    async def _ready(name, timeout_s=None, **k):
        return True

    monkeypatch.setattr(http_pool, "_acquire_client", _acquire)
    monkeypatch.setattr(lifecycle, "wait_for_agent_ready", _ready)

    asyncio.run(SkillService()._update_claude_md_skills_section(
        get_agent_client(AGENT), ["groom"]))

    (verdict,) = verdicts
    assert verdict["written"] is True
    final = (home / "CLAUDE.md").read_text()
    assert TEXT in final, "the skills write erased the instructions it raced"
    assert "## Platform Skills" in final and "/groom" in final
    if template_md:
        assert final.startswith("# Template")
    # skills GET, skills PUT (held while the delivery's GET + PUT run, then
    # refused with 412), one re-read, one write
    assert calls == ["GET", "PUT", "GET", "PUT", "GET", "PUT"]


def test_the_skills_write_rereads_once_and_then_gives_up(tmp_path, monkeypatch):
    """One re-read on a 412, never a loop: a CLAUDE.md that keeps changing is
    left as the last writer made it."""
    pytest.importorskip("docker", reason="backend venv required")
    import httpx

    from services.agent_client import get_agent_client, http_pool
    from services.skill_service import SkillService

    home = (tmp_path / "home").resolve()
    home.mkdir()
    (home / "CLAUDE.md").write_text("# v0\n")
    n = {"put": 0}

    def _someone_edits(h):
        n["put"] += 1
        (h / "CLAUDE.md").write_text(f"# edit {n['put']}\n")

    app = _agent_files_app(home, before_put=_someone_edits)
    calls: list = []

    async def _count(request):
        calls.append(request.method)

    monkeypatch.setattr(http_pool, "_acquire_client", lambda base_url: (httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=base_url,
        event_hooks={"request": [_count]}), False))

    asyncio.run(SkillService()._update_claude_md_skills_section(
        get_agent_client(AGENT), ["groom"]))

    assert calls == ["GET", "PUT", "GET", "PUT"]
    assert (home / "CLAUDE.md").read_text() == "# edit 2\n"
