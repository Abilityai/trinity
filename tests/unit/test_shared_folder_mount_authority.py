"""A shared-folder mount's mode follows the consumer owner's authority on the
source (core-agent.md §9.3 FR-1, FR-2).

A consumer mounts a source's ``shared-out`` while it holds the permission edge
to that source, with the access its owner holds there now: read-write when the
owner may manage the source (owner or admin), read-only when the owner can only
open it (a share), and nothing when the owner cannot open it or the consumer
has no owner. The create path, the rebuild path, the start-time drift check and
the folder routes read the one rule.

Real database (SQLite, and PostgreSQL where configured) through ``db_harness``;
only Docker is a double.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.unit

_TESTS = Path(__file__).resolve().parent.parent
_BACKEND = _TESTS.parent / "src" / "backend"
for _p in (_TESTS, _BACKEND):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from db_harness import db_backend  # noqa: E402,F401

SOURCE = "source-agent"
CONSUMER = "consumer-agent"
IN_PATH = f"/home/developer/shared-in/{SOURCE}"
SOURCE_VOLUME = f"agent-{SOURCE}-shared"


# --- fixtures -------------------------------------------------------------------


def _user(db, username, role="creator"):
    from db_models import UserCreate

    db.create_user(
        UserCreate(username=username, role=role, email=f"{username}@example.com")
    )


def _person(db, username):
    from models import User

    u = db.get_user_by_username(username)
    return User(id=u["id"], username=username, email=u["email"], role=u["role"])


@pytest.fixture
def world(db_backend):
    """Two people and an admin. The source exposes, the consumer consumes and
    holds the edge to the source; who owns the consumer is up to each test."""
    from database import db

    _user(db, "src-owner")
    _user(db, "other-person")
    _user(db, "fleet-admin", role="admin")
    db.register_agent_owner(SOURCE, "src-owner")
    db.upsert_shared_folder_config(SOURCE, expose_enabled=True)
    db.upsert_shared_folder_config(CONSUMER, consume_enabled=True)
    return db


def _own_consumer(db, owner):
    db.register_agent_owner(CONSUMER, owner)
    db.add_agent_permission(CONSUMER, SOURCE, owner)


def _built_mounts(monkeypatch, agent=CONSUMER):
    """Drive the real rebuild tail; capture the container's volume spec."""
    from services.agent_service import lifecycle as L

    captured = {}
    reached = []
    monkeypatch.setattr(L, "volume_get", AsyncMock(return_value=object()))
    monkeypatch.setattr(L, "volume_create", AsyncMock())

    async def _run(image, **kw):
        if image != "alpine":
            reached.append(image)
            captured.update(kw.get("volumes") or {})
        return SimpleNamespace(id="c", name=agent, status="created")

    monkeypatch.setattr(L, "containers_run", _run)
    sig = inspect.signature(L._provision_folders_and_run_agent_container)
    kwargs = dict(
        image="img",
        env_vars={},
        labels={},
        base_volumes={},
        ssh_port=2222,
        cpu="1",
        memory="1g",
        full_capabilities=False,
    )
    kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
    try:
        asyncio.run(L._provision_folders_and_run_agent_container(agent, **kwargs))
    except (
        Exception
    ):  # noqa: BLE001 — the tail's later steps need more doubles; the spec is built first
        pass
    # The container itself was run, so its volume spec is complete: an empty
    # answer means "nothing to mount", never "the build stopped earlier".
    assert reached == ["img"], "the rebuild tail never ran the agent container"
    return {
        v["bind"]: v["mode"]
        for v in captured.values()
        if v["bind"].startswith("/home/developer/shared-in/")
    }


def _created_mounts(monkeypatch, owner_username):
    """Drive the real create-path mount step; return the shared-in binds."""
    from services.agent_service import crud

    monkeypatch.setattr(crud, "volume_get", AsyncMock(return_value=object()))
    monkeypatch.setattr(crud, "volume_create", AsyncMock())
    monkeypatch.setattr(crud, "containers_run", AsyncMock())
    volumes = {}
    config = SimpleNamespace(name=CONSUMER)
    asyncio.run(
        crud._shared_folder_mounts(config, volumes, None, owner_username=owner_username)
    )
    return {
        v["bind"]: v["mode"]
        for v in volumes.values()
        if v["bind"].startswith("/home/developer/shared-in/")
    }


# --- FR-1: the rule, through the real rebuild tail --------------------------------


def test_a_same_owner_consumer_mounts_read_write(world, monkeypatch):
    _own_consumer(world, "src-owner")
    assert _built_mounts(monkeypatch) == {IN_PATH: "rw"}


def test_an_admin_owned_consumer_mounts_read_write(world, monkeypatch):
    _own_consumer(world, "fleet-admin")
    assert _built_mounts(monkeypatch) == {IN_PATH: "rw"}


def test_a_consumer_whose_owner_holds_a_share_mounts_read_only(world, monkeypatch):
    assert world.share_agent(SOURCE, "src-owner", "other-person@example.com")
    _own_consumer(world, "other-person")
    assert _built_mounts(monkeypatch) == {IN_PATH: "ro"}


def test_a_consumer_whose_owner_cannot_open_the_source_mounts_nothing(
    world, monkeypatch
):
    _own_consumer(world, "other-person")
    assert world.is_agent_permitted(CONSUMER, SOURCE)
    assert _built_mounts(monkeypatch) == {}


def test_a_consumer_with_no_owner_mounts_nothing(world, monkeypatch):
    world.add_agent_permission(CONSUMER, SOURCE, "src-owner")
    assert _built_mounts(monkeypatch) == {}


def test_without_the_edge_nothing_is_mounted_even_for_the_same_owner(
    world, monkeypatch
):
    world.register_agent_owner(CONSUMER, "src-owner")
    assert _built_mounts(monkeypatch) == {}


# --- FR-1: the create path reads the same rule ------------------------------------


@pytest.mark.parametrize(
    "owner, expected",
    [
        ("src-owner", {IN_PATH: "rw"}),
        ("other-person", {IN_PATH: "ro"}),
    ],
)
def test_the_create_path_and_the_rebuild_tail_agree(
    world, monkeypatch, owner, expected
):
    world.share_agent(SOURCE, "src-owner", "other-person@example.com")
    # At creation the ownership row is written after the mounts are built, so
    # the creator is passed in; the edge can already exist (a re-created member).
    world.add_agent_permission(CONSUMER, SOURCE, owner)
    assert _created_mounts(monkeypatch, owner) == expected
    world.register_agent_owner(CONSUMER, owner)
    assert _built_mounts(monkeypatch) == expected


def test_the_create_path_mounts_nothing_for_an_owner_without_access(world, monkeypatch):
    world.add_agent_permission(CONSUMER, SOURCE, "other-person")
    assert _created_mounts(monkeypatch, "other-person") == {}
    # The same step, the same edge, an owner with authority: it does mount.
    assert _created_mounts(monkeypatch, "src-owner") == {IN_PATH: "rw"}


# --- FR-1: the start-time drift check compares the mode ---------------------------


def _container(rw):
    return SimpleNamespace(
        attrs={
            "Mounts": [
                {
                    "Destination": IN_PATH,
                    "Name": SOURCE_VOLUME,
                    "RW": rw,
                    "Mode": "rw" if rw else "ro",
                },
            ]
        }
    )


def _matches(monkeypatch, container):
    from services.agent_service import helpers as h

    monkeypatch.setattr(h, "volume_get", AsyncMock(return_value=object()))
    return asyncio.run(h.check_shared_folder_mounts_match(container, CONSUMER))


def test_a_read_write_mount_where_the_rule_says_read_only_is_drift(world, monkeypatch):
    world.share_agent(SOURCE, "src-owner", "other-person@example.com")
    _own_consumer(world, "other-person")
    assert _matches(monkeypatch, _container(rw=True)) is False
    assert _matches(monkeypatch, _container(rw=False)) is True


def test_a_read_only_mount_where_the_rule_says_read_write_is_drift(world, monkeypatch):
    _own_consumer(world, "src-owner")
    assert _matches(monkeypatch, _container(rw=False)) is False
    assert _matches(monkeypatch, _container(rw=True)) is True


def test_a_mount_the_rule_no_longer_gives_is_drift(world, monkeypatch):
    _own_consumer(world, "other-person")
    assert _matches(monkeypatch, _container(rw=True)) is False
    assert _matches(monkeypatch, SimpleNamespace(attrs={"Mounts": []})) is True


# --- FR-2: the folder routes report the mode --------------------------------------


def _folder_doubles(monkeypatch, container):
    from services.agent_service import folders as f

    monkeypatch.setattr(f, "get_agent_container", lambda name: container)
    monkeypatch.setattr(f, "container_reload", AsyncMock())
    return f


def test_the_folders_view_reports_read_only_and_counts_a_mode_mismatch(
    world, monkeypatch
):
    world.share_agent(SOURCE, "src-owner", "other-person@example.com")
    _own_consumer(world, "other-person")
    container = _container(rw=True)
    container.status = "running"
    f = _folder_doubles(monkeypatch, container)
    person = _person(world, "other-person")

    view = asyncio.run(f.get_agent_folders_logic(CONSUMER, person))
    assert [
        (c["source_agent"], c["access_mode"]) for c in view["consumed_folders"]
    ] == [(SOURCE, "ro")]
    assert view["restart_required"] is True

    container.attrs["Mounts"][0]["RW"] = False
    view = asyncio.run(f.get_agent_folders_logic(CONSUMER, person))
    assert view["restart_required"] is False


def test_the_folders_view_keeps_currently_mounted_and_says_when_the_mode_differs(
    world, monkeypatch
):
    world.share_agent(SOURCE, "src-owner", "other-person@example.com")
    _own_consumer(world, "other-person")
    container = _container(rw=True)
    container.status = "running"
    f = _folder_doubles(monkeypatch, container)
    person = _person(world, "other-person")

    def _folder():
        (folder,) = asyncio.run(f.get_agent_folders_logic(CONSUMER, person))["consumed_folders"]
        return folder["access_mode"], folder["currently_mounted"], folder.get("mode_differs")

    # Mounted, with the other mode: still mounted; the mode differs.
    assert _folder() == ("ro", True, True)
    container.attrs["Mounts"][0]["RW"] = False
    assert _folder() == ("ro", True, False)
    container.attrs["Mounts"] = []
    assert _folder() == ("ro", False, False)


def test_the_consumers_view_carries_each_mode_and_drops_a_consumer_without_access(
    world, monkeypatch
):
    _user(world, "third-person")
    world.share_agent(SOURCE, "src-owner", "other-person@example.com")
    _own_consumer(world, "other-person")
    world.register_agent_owner("same-owner-consumer", "src-owner")
    world.upsert_shared_folder_config("same-owner-consumer", consume_enabled=True)
    world.add_agent_permission("same-owner-consumer", SOURCE, "src-owner")
    world.register_agent_owner("unrelated-consumer", "third-person")
    world.upsert_shared_folder_config("unrelated-consumer", consume_enabled=True)
    world.add_agent_permission("unrelated-consumer", SOURCE, "third-person")
    f = _folder_doubles(
        monkeypatch, SimpleNamespace(status="running", attrs={"Mounts": []})
    )

    out = asyncio.run(f.get_folder_consumers_logic(SOURCE, _person(world, "src-owner")))
    assert {c["agent_name"]: c["access_mode"] for c in out["consumers"]} == {
        CONSUMER: "ro",
        "same-owner-consumer": "rw",
    }

    avail = asyncio.run(
        f.get_available_shared_folders_logic(CONSUMER, _person(world, "other-person"))
    )
    assert [
        (a["source_agent"], a["access_mode"]) for a in avail["available_folders"]
    ] == [(SOURCE, "ro")]


def test_the_folders_view_counts_a_mount_the_rule_no_longer_gives(world, monkeypatch):
    world.share_agent(SOURCE, "src-owner", "other-person@example.com")
    _own_consumer(world, "other-person")
    container = _container(rw=False)
    container.status = "running"
    f = _folder_doubles(monkeypatch, container)
    person = _person(world, "other-person")
    assert asyncio.run(f.get_agent_folders_logic(CONSUMER, person))["restart_required"] is False

    world.unshare_agent_withdrawing_edges(SOURCE, "src-owner", "other-person@example.com")
    view = asyncio.run(f.get_agent_folders_logic(CONSUMER, person))
    assert view["consumed_folders"] == []
    assert view["restart_required"] is True

    # Turning consuming off leaves the same mount behind until the next start.
    world.share_agent(SOURCE, "src-owner", "other-person@example.com")
    world.add_agent_permission(CONSUMER, SOURCE, "other-person")
    world.upsert_shared_folder_config(CONSUMER, consume_enabled=False)
    view = asyncio.run(f.get_agent_folders_logic(CONSUMER, person))
    assert view["restart_required"] is True


# --- the Files routes over a read-only shared folder --------------------------------


class _AgentAnswer:
    """What an agent server answers a change it could not make."""

    status_code = 500
    text = '{"detail": "Internal Server Error"}'

    def json(self):
        return {"detail": "Internal Server Error"}


@pytest.fixture
def files_over(monkeypatch):
    """The Files routes of CONSUMER, whose container mounts SOURCE's folder;
    ``state.rw`` sets the mount's mode. The agent server is recorded."""
    from services.agent_service import files

    state = SimpleNamespace(rw=False, calls=[])

    def _container(name):
        return SimpleNamespace(status="running", attrs={"Mounts": [
            {"Destination": "/home/developer", "Name": f"agent-{CONSUMER}-workspace", "RW": True},
            {"Destination": IN_PATH, "Name": SOURCE_VOLUME, "RW": state.rw},
        ]})

    async def _nothing(*a, **k):
        return None

    async def _verified(*a, **k):
        return True

    async def _agent(agent_name, method, path, **kwargs):
        state.calls.append((method, kwargs.get("params", {}).get("path")))
        if state.rw:
            return SimpleNamespace(status_code=200, json=lambda: {"success": True})
        return _AgentAnswer()

    monkeypatch.setattr(files, "db", SimpleNamespace(
        can_user_access_agent=lambda u, a: True,
        # trinity-enterprise#1636: the owner keeps nothing here; a list that
        # cannot be read would refuse every path.
        get_guardrails_config=lambda a, strict=False: None))
    monkeypatch.setattr(files, "_may_reach_for_path", lambda *a, **k: True)
    monkeypatch.setattr(files, "_require_skill_capability", _nothing)
    monkeypatch.setattr(files, "_enforce_tier", AsyncMock(return_value="owner"))
    monkeypatch.setattr(files, "get_agent_container", _container)
    monkeypatch.setattr(files, "container_reload", _nothing)
    monkeypatch.setattr(files, "_refuse_share_write_on_unverified_image", _verified)
    monkeypatch.setattr(files, "_audit_mutation", _nothing)
    monkeypatch.setattr(files, "_audit_agent_refusal", _nothing)
    monkeypatch.setattr(files, "agent_http_request", _agent)
    state.files = files
    return state


_FILES_USER = SimpleNamespace(username="other-person", id=7)
_FILES_REQ = SimpleNamespace(method="PUT", scope={"path": f"/api/agents/{CONSUMER}/files"},
                             client=None, state=SimpleNamespace())


def _files_call(state, verb, path):
    f = state.files
    if verb == "write":
        coro = f.update_agent_file_logic(CONSUMER, path, "x", _FILES_USER, _FILES_REQ)
    elif verb == "mkdir":
        coro = f.create_agent_folder_logic(CONSUMER, path, _FILES_USER, _FILES_REQ)
    else:
        coro = f.delete_agent_file_logic(CONSUMER, path, _FILES_USER, _FILES_REQ)
    return asyncio.run(coro)


_INTO_THE_FOLDER = [
    ("write", f"shared-in/{SOURCE}/notes.txt"),
    ("write", f"{IN_PATH}/deeper/notes.txt"),
    ("write", f"/home/developer/shared-in/x/../{SOURCE}/notes.txt"),
    ("mkdir", f"shared-in/{SOURCE}/new-folder"),
    ("delete", f"shared-in/{SOURCE}/notes.txt"),
    ("delete", f"shared-in/{SOURCE}"),
    ("delete", "shared-in"),
]


@pytest.mark.parametrize("verb,path", _INTO_THE_FOLDER)
def test_a_change_inside_a_read_only_shared_folder_is_refused_with_a_clear_reason(
    files_over, verb, path
):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as e:
        _files_call(files_over, verb, path)
    assert e.value.status_code == 409
    assert e.value.detail["code"] == "read_only_folder"
    assert "read-only" in e.value.detail["message"]
    assert files_over.calls == []


@pytest.mark.parametrize("verb,path", _INTO_THE_FOLDER)
def test_the_same_change_reaches_the_agent_when_the_folder_is_mounted_read_write(
    files_over, verb, path
):
    files_over.rw = True
    assert _files_call(files_over, verb, path) == {"success": True}
    assert len(files_over.calls) == 1


@pytest.mark.parametrize("verb,path", [
    ("write", "notes.txt"),
    ("write", f"shared-in/{SOURCE}-other/notes.txt"),
    ("mkdir", "shared-in-local"),
    ("delete", f"shared-in/{SOURCE}-other"),
])
def test_a_change_outside_the_read_only_folder_goes_to_the_agent(files_over, verb, path):
    from fastapi import HTTPException

    # The agent's own answer comes back (here its error), so the backend did
    # not refuse it.
    with pytest.raises(HTTPException) as e:
        _files_call(files_over, verb, path)
    assert e.value.status_code == 500
    assert len(files_over.calls) == 1


# --- the read-only answer beside the Files path rules ---------------------------
#
# The same three routes, with the real path table, tier refusal, image check and
# agent-refusal audit; only the caller's tier, Docker and the agent server are
# doubles. Each refusal the path rules make comes first and reads the same
# whatever is mounted at the path; the read-only answer follows them, before the
# agent is asked.


class _Answer:
    def __init__(self, body, status_code=200):
        self._body, self.status_code = body, status_code
        self.text = str(body)

    def json(self):
        return self._body


@pytest.fixture
def files_rules(monkeypatch):
    from services import file_path_policy as policy
    from services.agent_service import files

    state = SimpleNamespace(tier=policy.SHARE, access=True, mounts={}, image_verified=True,
                            agent_answer=None, calls=[], audit=[], files=files, policy=policy)

    def _container(name):
        mounts = [{"Destination": "/home/developer", "Name": f"agent-{CONSUMER}-workspace", "RW": True}]
        mounts += [{"Destination": dest, "Name": SOURCE_VOLUME, "RW": rw} for dest, rw in state.mounts.items()]
        return SimpleNamespace(status="running", id="c-consumer", attrs={"Image": "sha256:img", "Mounts": mounts})

    async def _nothing(*a, **k):
        return None

    async def _audit(action, request, user, agent_name, path, status, tier, **extra):
        state.audit.append((action, status, tier, extra))

    async def _agent(agent_name, method, path, **kwargs):
        state.calls.append((method, kwargs.get("params", {}).get("path")))
        return state.agent_answer or _Answer({"success": True})

    async def _probe(container, command, timeout=None):
        return {"exit_code": 0 if state.image_verified else 1, "output": "", "timed_out": False}

    monkeypatch.setattr(files, "db", SimpleNamespace(
        can_user_access_agent=lambda u, a: state.access,
        get_guardrails_config=lambda a, strict=False: {}))
    monkeypatch.setattr(files, "agent_may_reach", lambda *a, **k: True)
    monkeypatch.setattr(files, "_may_reach_for_path", lambda *a, **k: True)
    monkeypatch.setattr(files, "_caller_tier", lambda user, agent_name: state.tier)
    monkeypatch.setattr(files, "get_agent_container", _container)
    monkeypatch.setattr(files, "container_reload", _nothing)
    monkeypatch.setattr(files, "_require_skill_capability", _nothing)
    monkeypatch.setattr(files, "_audit_mutation", _audit)
    monkeypatch.setattr(files, "agent_http_request", _agent)
    monkeypatch.setattr(files, "execute_command_in_container", _probe)
    # Every image probe the Files routes keep, so a verdict cached by one case
    # (an unverified image) never answers for the next. Found by name rather
    # than listed, so a probe added later is reset as well.
    caches = [n for n in vars(files) if n.endswith("_PROBE_CACHE")]
    assert {"_READ_POLICY_PROBE_CACHE", "_WRITE_POLICY_PROBE_CACHE"} <= set(caches)
    for cache in caches:
        monkeypatch.setattr(files, cache, {})
    return state


def _answer_of(state, verb, path):
    """(status, detail) of one call; (200, None) when it went through."""
    from fastapi import HTTPException

    try:
        _files_call(state, verb, path)
    except HTTPException as e:
        return e.status_code, e.detail
    return 200, None


_VERBS = ("write", "mkdir", "delete")
_READ_ONLY_PATH = f"shared-in/{SOURCE}/notes.txt"


@pytest.mark.parametrize("verb", _VERBS)
def test_a_path_that_takes_the_owner_tier_is_refused_by_that_rule_whatever_is_mounted_there(
    files_rules, verb
):
    answers = []
    for mounted in ({}, {"/home/developer/scripts": True}, {"/home/developer/scripts": False}):
        files_rules.mounts, files_rules.audit = mounted, []
        answers.append(_answer_of(files_rules, verb, "scripts/report.py"))
        assert files_rules.audit == [(f"file_{verb}_refused", 403, files_rules.policy.SHARE,
                                      {"code": files_rules.policy.OWNER_TIER})]
    status, detail = answers[0]
    assert status == 403 and detail["code"] == files_rules.policy.OWNER_TIER
    assert detail["message"] == files_rules.files._SHARE_TIER_MESSAGE
    assert answers == [answers[0]] * 3
    assert files_rules.calls == []


@pytest.mark.parametrize("verb", _VERBS)
def test_a_caller_without_access_gets_the_same_answer_whatever_is_mounted(files_rules, verb):
    files_rules.access = False
    answers = []
    for mounted in ({}, {IN_PATH: True}, {IN_PATH: False}):
        files_rules.mounts = mounted
        answers.append(_answer_of(files_rules, verb, _READ_ONLY_PATH))
    assert answers[0][0] == 403 and answers == [answers[0]] * 3
    assert files_rules.calls == [] and files_rules.audit == []


@pytest.mark.parametrize("verb", _VERBS)
@pytest.mark.parametrize("tier", ["owner", "share", "key"])
def test_every_tier_the_path_rules_let_through_gets_the_read_only_answer(files_rules, verb, tier):
    files_rules.tier = tier
    files_rules.mounts = {IN_PATH: False}
    status, detail = _answer_of(files_rules, verb, _READ_ONLY_PATH)
    assert (status, detail["code"]) == (409, "read_only_folder")
    assert files_rules.calls == []
    files_rules.mounts = {IN_PATH: True}
    assert _answer_of(files_rules, verb, _READ_ONLY_PATH) == (200, None)
    assert len(files_rules.calls) == 1


@pytest.mark.parametrize("verb", _VERBS)
def test_the_read_only_answer_comes_before_the_image_check(files_rules, verb):
    files_rules.image_verified = False
    files_rules.mounts = {IN_PATH: False}
    status, detail = _answer_of(files_rules, verb, _READ_ONLY_PATH)
    assert (status, detail["code"]) == (409, "read_only_folder")
    files_rules.mounts = {IN_PATH: True}
    status, detail = _answer_of(files_rules, verb, _READ_ONLY_PATH)
    assert (status, detail["code"]) == (403, "agent_restart_required")
    assert files_rules.calls == []


@pytest.mark.parametrize("verb", _VERBS)
@pytest.mark.parametrize("tier", ["owner", "share", "key"])
def test_a_change_inside_a_read_only_folder_gets_the_read_only_answer_before_the_agents_own_rules(
    files_rules, verb, tier
):
    """Nobody can change a file there, whoever asks, so the answer says so and
    leaves no audit row, like the running check. The agent server's own rules
    (here: a folder the agent runs scripts from) are not reached."""
    files_rules.tier = tier
    files_rules.mounts = {IN_PATH: False}
    files_rules.agent_answer = _Answer({"detail": {"code": "run_folder", "message": "no"}}, status_code=403)
    status, detail = _answer_of(files_rules, verb, f"shared-in/{SOURCE}/tools/run.py")
    assert (status, detail["code"]) == (409, "read_only_folder")
    assert detail["message"] == files_rules.files._READ_ONLY_MESSAGE
    assert files_rules.calls == [] and files_rules.audit == []


@pytest.mark.parametrize("verb", _VERBS)
@pytest.mark.parametrize("tier", ["owner", "share"])
def test_the_agent_servers_own_refusals_still_pass_on_beside_a_read_only_folder(files_rules, verb, tier):
    files_rules.tier = tier
    files_rules.mounts = {IN_PATH: False}
    body = {"detail": {"code": "run_folder", "message": "no"}}
    files_rules.agent_answer = _Answer(body, status_code=403)
    status, detail = _answer_of(files_rules, verb, "data/py/helper.py")
    assert (status, detail) == (403, body["detail"])
    assert len(files_rules.calls) == 1
    assert files_rules.audit == [(f"file_{verb}_refused", 403, tier, {"code": "run_folder", "rule": "run_folder"})]
