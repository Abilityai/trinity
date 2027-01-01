"""trinity-enterprise#1350: who may name a dearer level for one turn.

An agent on the managed model source runs at its own level. A turn may name
another one, and a dearer one is paid by the instance, so only a person at the
owner tier (the agent's owner or an admin) may name it. Every other caller the
turn routes admit (a shared person, an agent's key, the system key) is refused
in a sentence before anything is claimed, written or sent. The tier is the one
the platform already computes (`dependencies.agent_viewer_tier`).
"""
import asyncio
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from unit.test_2796_dispatch_model_validation import (
    CHAT_ENDPOINT,
    SESSION_ENDPOINT,
    TASK_ENDPOINT,
    _CHAT_MOD,
    _DISPATCH,
    _Reached,
    _session_env,
    _task_env,
)
import dependencies
from models import ChatMessageRequest, ParallelTaskRequest, SessionMessageRequest, User
from services import model_source_provider as msp
from services.dispatch_admission_service import ChatAdmissionReplay
from services.model_catalog import InvalidModelError, validate_dispatch_model

LEVELS = ("level-a", "level-b", "level-c")  # cheap to dear
OWN = "level-b"
SENTENCE = "Only the owner may name a dearer level."


class _Provider:
    def __init__(self, managed=("agent1",)):
        self.managed = set(managed)
        self.asked = []

    def agent_env(self, agent_name, runtime):
        return None

    def is_managed(self, agent_name):
        return agent_name in self.managed

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        self.asked.append((requested, stored, owner_tier))
        level = requested or OWN
        if not stored and not owner_tier and LEVELS.index(level) > LEVELS.index(OWN):
            raise InvalidModelError(SENTENCE)
        return level

    def on_other_choice(self, agent_name):
        pass


@pytest.fixture(autouse=True)
def _inert():
    msp.clear_provider()
    yield
    msp.clear_provider()


def _user(username="olive", role="creator", **fields):
    return User(id=7, username=username, role=role, email=f"{username}@example.com", **fields)


OWNER = {
    "owner": lambda: _user(),
    "owner-own-key": lambda: _user(mcp_scope="user"),
    "admin": lambda: _user("adam", role="admin"),
}
OTHERS = {
    "shared-person": lambda: _user("sam", role="user"),
    # An agent's key resolves to its owner and carries the owner's name and
    # role: the caller that must not pass for them.
    "peer-agent-of-the-owner": lambda: _user(agent_name="peer", mcp_scope="agent"),
    "peer-agent-of-an-admin": lambda: _user("adam", role="admin", agent_name="peer", mcp_scope="agent"),
    "the-agent-itself": lambda: _user(agent_name="agent1", mcp_scope="agent"),
    "system-key": lambda: _user("adam", role="admin", mcp_scope="system"),
    "connector-key": lambda: _user(connector_agent="agent1", mcp_scope="connector"),
    "unknown-scope": lambda: _user(mcp_scope="made-up-later"),
}


@contextmanager
def _ownership():
    """Olive owns agent1, Adam is an admin, Sam is shared it."""
    db = MagicMock()
    db.can_user_share_agent.side_effect = lambda username, agent: username in ("olive", "adam")
    db.is_agent_permitted.return_value = True
    db.get_running_turn_attribution.return_value = []
    with patch.object(dependencies, "db", db):
        yield db


def _chat(user, model):
    admit = AsyncMock(return_value=ChatAdmissionReplay(
        execution_id="e1", in_flight=False, snapshot={"ok": True}))
    with patch.object(_CHAT_MOD, "get_agent_container", return_value=MagicMock(status="running")), \
         patch.object(_CHAT_MOD.connector_service, "is_connector_principal", return_value=False), \
         patch.object(_DISPATCH, "admit_chat_request", admit):
        try:
            asyncio.run(CHAT_ENDPOINT(
                request=ChatMessageRequest(message="hi", model=model), name="agent1",
                current_user=user, x_source_agent=None, x_via_mcp=None, idempotency_key="k1"))
        except Exception as e:  # noqa: BLE001
            assert not admit.await_count
            return e
    return admit.await_args.kwargs["request"].model


def _task(user, model):
    with _task_env() as m, \
         patch.object(_CHAT_MOD.connector_service, "is_connector_principal", return_value=False):
        try:
            asyncio.run(TASK_ENDPOINT(
                request=ParallelTaskRequest(message="hi", model=model), name="agent1",
                current_user=user, x_source_agent=None, x_via_mcp=None, idempotency_key="k1",
                x_event_trigger=None, x_internal_secret=None))
        except Exception as e:  # noqa: BLE001
            m["idem"].begin.assert_not_called()
            m["db"].create_task_execution.assert_not_called()
            m["task_service"].execute_task.assert_not_awaited()
            return e
    return m["task_service"].execute_task.await_args.kwargs["model"]


def _session(user, model):
    body = SessionMessageRequest(message="hi", model=model)
    with _session_env() as db:
        db.get_session.return_value.user_id = user.id
        db.add_session_message.side_effect = _Reached
        try:
            asyncio.run(SESSION_ENDPOINT(
                name="agent1", session_id="sess1", body=body, current_user=user))
        except _Reached:
            return body.model
        except Exception as e:  # noqa: BLE001
            db.add_session_message.assert_not_called()
            return e


DOORS = {"chat": _chat, "task": _task, "session": _session}


@pytest.mark.parametrize("who", OTHERS)
@pytest.mark.parametrize("door", DOORS)
def test_a_dearer_level_is_refused_for_anyone_else_before_anything_runs(door, who):
    msp.register_provider(_Provider())
    with _ownership():
        got = DOORS[door](OTHERS[who](), "level-c")
    assert getattr(got, "status_code", None) == 422, got
    assert got.detail == SENTENCE


@pytest.mark.parametrize("who", OWNER)
@pytest.mark.parametrize("door", DOORS)
def test_the_owner_or_an_admin_may_name_a_dearer_level(door, who):
    msp.register_provider(_Provider())
    with _ownership():
        assert DOORS[door](OWNER[who](), "level-c") == "level-c"


@pytest.mark.parametrize("model,want", [("level-a", "level-a"), ("level-b", "level-b"), (None, "level-b")])
@pytest.mark.parametrize("who", ["shared-person", "peer-agent-of-the-owner"])
@pytest.mark.parametrize("door", DOORS)
def test_the_same_a_cheaper_or_no_level_stays_allowed(door, who, model, want):
    msp.register_provider(_Provider())
    with _ownership():
        assert DOORS[door](OTHERS[who](), model) == want


@pytest.mark.parametrize("provider", [None, "off-the-source"])
@pytest.mark.parametrize("door", DOORS)
def test_an_unmanaged_agent_is_not_asked_who(door, provider):
    if provider:
        msp.register_provider(_Provider(managed=()))
    with _ownership(), patch.object(dependencies, "agent_viewer_tier",
                                    side_effect=AssertionError("asked")):
        assert DOORS[door](_user("sam", role="user"), "claude-sonnet-5") == "claude-sonnet-5"


# --- the seam's own gate --------------------------------------------------------


def test_a_caller_the_route_does_not_name_is_not_the_owner():
    msp.register_provider(_Provider())
    with pytest.raises(InvalidModelError, match="dearer"):
        msp.validate_dispatch("agent1", "level-c", "opencode")


def test_a_tier_that_cannot_be_read_is_not_the_owner():
    msp.register_provider(_Provider())

    def broken():
        raise RuntimeError("database gone")

    with pytest.raises(InvalidModelError, match="dearer"):
        msp.validate_dispatch("agent1", "level-c", "opencode", owner_tier=broken)


def test_only_true_is_the_owner():
    msp.register_provider(_Provider())
    with pytest.raises(InvalidModelError, match="dearer"):
        msp.validate_dispatch("agent1", "level-c", "opencode", owner_tier=lambda: "yes")


def test_a_blank_request_reads_no_tier():
    msp.register_provider(_Provider())
    asked = []
    assert msp.validate_dispatch("agent1", " ", "opencode", owner_tier=lambda: asked.append(1)) == OWN
    assert asked == []


def test_a_stored_level_stays_honoured():
    """The owner's schedule or setting that stored it, on the dispatch path."""
    p = _Provider()
    msp.register_provider(p)
    assert msp.stored_pin_model("agent1", "opencode", "level-c") == "level-c"
    assert msp.managed_default_model("agent1", "opencode", "level-c") == "level-c"
    assert all(stored for _, stored, _ in p.asked)


def test_with_no_provider_the_argument_changes_nothing():
    def never():
        raise AssertionError("asked")

    assert msp.validate_dispatch("agent1", "claude-sonnet-5", "claude-code", owner_tier=never) \
        == validate_dispatch_model("claude-sonnet-5", runtime="claude-code")
