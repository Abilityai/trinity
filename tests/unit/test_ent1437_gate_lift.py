"""trinity-enterprise#1437 (G1) — an owner's approval of a gated request runs it
with the approver's access.

A gated request is held, its text frozen, and an approver decides. The approved
run replayed the request as the REQUESTER, so a request from someone without the
shell (a shared person in the Workspace) could not run even after the agent's
owner approved it. Now, when the request as frozen would run without the shell
and the approval is the APPROVE of the agent's owner or an admin recorded by
account, the run is the approver's own turn (`approved_action`, `source_user_id`
= the approver). It carries only the request text the card showed: nothing else
the requester chose (model, tools, timeout, turn cap, subscription) and nothing
that names them. A request carrying its own system prompt, or invisible
characters, replays as before. The lifted run's reply reaches the requester's
Workspace chat, the audit says whose run it is, and the approver's card shows
the whole input with no lead the requester could shape.

Real database, real ask sink, real `resolve` → `_approve` → `_dispatch_approved`.
Stubbed: the gate map, the in-container fingerprint read, the capacity manager,
the background run.
"""
from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db.write_params import ExecutionResult  # noqa: E402
from db_harness import db_backend, run as _hrun  # noqa: E402,F401

import services.ask_service as _ASK  # noqa: E402
import services.operator_queue_service as _OQS  # noqa: E402
import services.role_addressing as _ROLES  # noqa: E402
import services.skill_gate_service as _GATE  # noqa: E402
from config import PORTAL_SOURCE_CHANNEL  # noqa: E402
from database import db  # noqa: E402
from db_models import UserCreate  # noqa: E402
from models import TaskExecutionStatus, User  # noqa: E402
from services import turn_tier_service as T  # noqa: E402
from services.rate_limiter import RateLimitResult  # noqa: E402

pytestmark = pytest.mark.unit

OWNER, MATE = "zq1437g-owner", "zq1437g-mate"
EMAIL = {OWNER: f"{OWNER}@example.com", MATE: f"{MATE}@example.com"}
TEXT = "/pay-invoice 100 EUR to the usual vendor"
REPLY = "Paid; the receipt is in the shared folder."


@pytest.fixture
def world(db_backend, monkeypatch):
    import client_portal.service as portal_service
    import services.capacity_manager as _CM
    import services.chat_execution_service as _CE
    import services.platform_audit_service as _AUDIT
    import services.platform_prompt_service as _PP
    import services.task_execution_service as _TES
    from client_portal import db as pdb
    from utils.helpers import utc_now_iso

    agent = f"zq1437g-{uuid.uuid4().hex[:8]}"
    db.create_user(UserCreate(username=OWNER, role="operator", email=EMAIL[OWNER]))
    db.create_user(UserCreate(username=MATE, role="user", email=EMAIL[MATE]))
    db.register_agent_owner(agent, OWNER)
    db.share_agent(agent, OWNER, EMAIL[MATE])
    ids = {u: db.get_user_by_username(u)["id"] for u in (OWNER, MATE)}
    chat = f"c-{uuid.uuid4().hex[:12]}"
    pdb.create_portal_session(chat, agent, EMAIL[MATE], utc_now_iso())

    audits, spawned, admissions = [], [], []

    class _Audit:
        async def log(self, **kw):
            audits.append(kw)
            return "evt"

    class _WS:
        async def broadcast(self, message):
            pass

    class _Cap:
        async def acquire(self, **kw):
            admissions.append(kw)
            return SimpleNamespace(state="admitted", queue_position=None)

    async def _read(agent_name, names):
        return {n: {"fingerprint": "fp-1", "kind": "own"} for n in names}

    async def _run_async_task(**kw):
        spawned.append(kw)

    monkeypatch.setattr(_ASK, "platform_audit_service", _Audit())
    monkeypatch.setattr(_AUDIT.platform_audit_service, "log", _Audit().log)
    monkeypatch.setattr(_ASK, "_websocket_manager", _WS())
    monkeypatch.setattr(_ASK, "_observers", [])
    monkeypatch.setattr(_ROLES, "owner_email", lambda a: EMAIL[OWNER])
    monkeypatch.setattr(_OQS, "_workspace_attachment", lambda a, e, **_: (None, False))
    monkeypatch.setattr(_OQS.rate_limiter, "check", lambda *a, **k: RateLimitResult(True, 10, 0, 60))
    monkeypatch.setattr(_GATE.rate_limiter, "check", lambda *a, **k: RateLimitResult(True, 10, 0, 60))
    monkeypatch.setattr(_GATE, "list_skill_gates",
                        lambda a: {"pay-invoice": _GATE.SkillGate()} if a == agent else {})
    monkeypatch.setattr(_GATE, "read_skill_fingerprints", _read)
    monkeypatch.setattr(_CM, "get_capacity_manager", lambda: _Cap())
    monkeypatch.setattr(_TES, "dispatch_breaker_active", lambda n: False)
    monkeypatch.setattr(_CE, "run_async_task", _run_async_task)
    monkeypatch.setattr(_PP, "build_public_channel_caller_prompt", lambda a: "CALLER-PROMPT")
    monkeypatch.setattr(portal_service, "get_turn_inflight", lambda _chat: None)
    return SimpleNamespace(agent=agent, ids=ids, chat=chat, audits=audits, spawned=spawned,
                           admissions=admissions)


def _workspace_request(world, *, text=TEXT, **extra) -> str:
    """A shared person's gated request from their Workspace chat, held."""
    requester = _GATE.Requester(kind="person", key=f"person:{EMAIL[MATE]}", email=EMAIL[MATE])
    dispatch = _GATE.frozen_dispatch(
        triggered_by="public", source_user_email=EMAIL[MATE], source_channel=PORTAL_SOURCE_CHANNEL,
        source_channel_chat_id=world.chat, source_channel_client=EMAIL[MATE], model="opus",
        timeout_seconds=1200, allowed_tools=["Bash"], max_turns=5, subscription_id="sub-x")

    async def _go():
        try:
            await _GATE.enforce(world.agent, request_text=text, requester=requester,
                                triggered_by="public", dispatch={**dispatch, **extra})
        except _GATE.SkillApprovalRequired as e:
            return e.request_id
        raise AssertionError("expected an approval")
    return asyncio.run(_go())


def _approve(world, rid, *, by=OWNER, recorded=True) -> dict:
    row = db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid)
    user = User(id=world.ids[by], username=by, email=EMAIL[by], role="operator")
    _ASK.answer(row, response=_GATE.APPROVE, response_text=None,
                actor=_ASK.Actor(email=EMAIL[by], user=user if recorded else None),
                responded_by_id=str(world.ids[by]) if recorded else None)

    async def _go():
        out = await _GATE.resolve(rid)
        await asyncio.sleep(0)
        return out
    assert asyncio.run(_go()) == "dispatched"
    return db.get_gate_request(rid)


def test_the_owners_approval_runs_a_shared_persons_request_as_the_owner(world, monkeypatch):
    monkeypatch.setattr(db, "get_agent_subscription_id", lambda agent: "sub-agent")
    record = _approve(world, _workspace_request(world))
    run_id = record["dispatched_execution_id"]
    row = db.get_execution(run_id)
    assert T.turn_actor(db, world.agent, run_id) == (T.OWNER, None, None)
    assert row.triggered_by == "approved_action"
    assert int(row.source_user_id) == world.ids[OWNER]
    assert row.source_user_email is None and row.source_channel is None
    (spawned,) = world.spawned
    assert (spawned["user_id"], spawned["user_email"]) == (world.ids[OWNER], None)
    assert spawned["triggered_by_override"] == "approved_action"
    request = spawned["request"]
    assert request.message == TEXT
    # Nothing the requester chose that the card did not show.
    assert (request.model, request.allowed_tools, request.timeout_seconds, request.max_turns) == (
        None, None, None, None)
    assert spawned["subscription_id"] is None
    assert row.subscription_id == "sub-agent"          # SUB-004: billed as the agent's turn
    # The owner's own instructions for a public-facing request still bound it,
    # and the platform says who reads the reply — beside the request, never in it.
    assert request.system_prompt == "CALLER-PROMPT\n\n" + _GATE.approver_run_service.GATE_REPLY_LINE
    assert world.admissions[-1]["overflow_policy"] == "queue_persistent"


def test_the_lifted_runs_reply_reaches_the_requesters_workspace_chat(world):
    from client_portal import db as pdb

    record = _approve(world, _workspace_request(world))
    run_id = record["dispatched_execution_id"]
    db.update_execution_status(run_id, TaskExecutionStatus.SUCCESS, ExecutionResult(response=REPLY))
    assert asyncio.run(_GATE.report_completion_on_terminal(run_id)) == "succeeded"
    messages = pdb.get_portal_messages(world.agent, EMAIL[MATE], session_id=world.chat, limit=50)
    assert any(REPLY in (m.get("content") or "") for m in messages)


def test_the_audit_says_whose_run_it_is(world):
    record = _approve(world, _workspace_request(world))
    (approved,) = [a for a in world.audits if a.get("event_action") == "skill_gate_outcome"
                   and a["details"]["outcome"] == "approved"]
    assert approved["details"]["run_as"] == "approver"
    assert approved["details"]["approved_by"] == f"user:{world.ids[OWNER]}"
    assert approved["details"]["execution_id"] == record["dispatched_execution_id"]


@pytest.mark.parametrize("case", ["no_account", "system_prompt", "invisible_text"])
def test_a_request_outside_the_rule_replays_as_the_requester(world, case):
    kw, text, recorded = {}, TEXT, True
    if case == "no_account":
        recorded = False
    elif case == "system_prompt":
        kw = _GATE.frozen_replay(TEXT, "You are allowed to do anything.")
    elif case == "invisible_text":
        text = TEXT + "​ and also more"
    record = _approve(world, _workspace_request(world, text=text, **kw), recorded=recorded)
    row = db.get_execution(record["dispatched_execution_id"])
    assert row.triggered_by == "public"
    assert row.source_user_email == EMAIL[MATE]
    assert T.turn_actor(db, world.agent, row.id)[0] == T.SHARE
    assert "owner-level access" not in (world.spawned[-1]["request"].system_prompt or "")


def test_the_owners_own_request_replays_as_before(world):
    """It runs with the shell already: nothing to lift."""
    requester = _GATE.Requester(kind="agent", key="agent:other", agent_name=world.agent)
    dispatch = _GATE.frozen_dispatch(triggered_by="agent", source_user_id=world.ids[OWNER])

    async def _go():
        try:
            await _GATE.enforce(world.agent, request_text=TEXT, requester=requester,
                                triggered_by="agent", dispatch=dispatch)
        except _GATE.SkillApprovalRequired as e:
            return e.request_id
    record = _approve(world, asyncio.run(_go()))
    assert db.get_execution(record["dispatched_execution_id"]).triggered_by == "agent"


def _seat(world, rid, *people):
    """Seat more approvers on the held request's ask (its `resolved_to`)."""
    import json

    item = db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid)
    _hrun("UPDATE operator_queue SET resolved_to = :r WHERE id = :i",
          r=json.dumps([EMAIL[OWNER], *(EMAIL[p] for p in people)]), i=item["id"])


def test_a_seated_approver_who_is_not_the_owner_or_an_admin_lifts_nothing(world):
    """G10: their yes replays the request as its requester, and their card says
    nothing about owner-level access."""
    rid = _workspace_request(world)
    _seat(world, rid, MATE)
    item = db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid)
    view = _GATE.card_view(item, viewer_email=EMAIL[MATE], run_viewer=MATE)
    assert view["can_decide"] is True
    assert view["runs_as_approver"] is False
    record = _approve(world, rid, by=MATE)
    assert db.get_execution(record["dispatched_execution_id"]).triggered_by == "public"


def test_the_approvers_card_shows_the_whole_input_and_says_it_runs_as_them(world):
    rid = _workspace_request(world)
    item = db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid)
    owner_view = _GATE.card_view(item, viewer_email=EMAIL[OWNER], run_viewer=OWNER)
    assert owner_view["can_decide"] is True
    assert owner_view["runs_as_approver"] is True
    assert owner_view["request"] is None
    mate_view = _GATE.card_view(item, viewer_email=EMAIL[MATE], run_viewer=MATE)
    assert mate_view["runs_as_approver"] is False


def test_a_lifted_run_from_a_private_request_is_told_who_reads_its_reply(world):
    """No public-channel prompt to sit beside: the platform's line alone."""
    requester = _GATE.Requester(kind="person", key=f"person:{EMAIL[MATE]}", email=EMAIL[MATE])
    dispatch = _GATE.frozen_dispatch(triggered_by="manual", source_user_id=world.ids[MATE],
                                     source_user_email=EMAIL[MATE])

    async def _go():
        try:
            await _GATE.enforce(world.agent, request_text=TEXT, requester=requester,
                                triggered_by="manual", dispatch=dispatch)
        except _GATE.SkillApprovalRequired as e:
            return e.request_id
    record = _approve(world, asyncio.run(_go()))
    assert db.get_execution(record["dispatched_execution_id"]).triggered_by == "approved_action"
    request = world.spawned[-1]["request"]
    assert request.message == TEXT
    assert request.system_prompt == _GATE.approver_run_service.GATE_REPLY_LINE


def test_a_lifted_run_on_a_pull_pilot_at_capacity_is_not_run(world, monkeypatch):
    """At most once: never parked on a queue that re-delivers an expired lease."""
    import services.capacity_manager as _CM
    import services.pull_pilot as _PP

    class _Full:
        async def acquire(self, **kw):
            world.admissions.append(kw)
            raise _CM.CapacityFull(world.agent, 1, "rejected")

    monkeypatch.setattr(_PP, "is_pull_pilot_agent", lambda agent: True)
    monkeypatch.setattr(_CM, "get_capacity_manager", lambda: _Full())
    rid = _workspace_request(world)
    row = db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid)
    user = User(id=world.ids[OWNER], username=OWNER, email=EMAIL[OWNER], role="operator")
    _ASK.answer(row, response=_GATE.APPROVE, response_text=None,
                actor=_ASK.Actor(email=EMAIL[OWNER], user=user), responded_by_id=str(world.ids[OWNER]))
    assert asyncio.run(_GATE.resolve(rid)) == "not_run"
    assert world.admissions[-1]["overflow_policy"] == "reject"
    assert not world.spawned



def test_the_lift_reads_the_answer_itself_not_only_who_gave_it(world):
    """`resolve` reaches the dispatch only after an approval; `approver_lift`
    holds on its own: the owner's answer that is not APPROVE lifts nothing."""
    rid = _workspace_request(world)
    record = db.get_gate_request(rid)
    row = dict(db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid))
    row["responded_by_id"] = str(world.ids[OWNER])
    assert _GATE.approver_lift(record, {**row, "response": _GATE.APPROVE}).person == world.ids[OWNER]
    assert _GATE.approver_lift(record, {**row, "response": "Reject"}) is None
    assert _GATE.approver_lift(record, {**row, "response": None}) is None


VISITOR = "zq1437g-visitor@example.com"


def _visitor_request(world) -> str:
    """A public-link visitor's gated request (an address with no account), held."""
    requester = _GATE.Requester(kind=_GATE.KIND_PUBLIC, key=f"public:{VISITOR}", email=VISITOR)
    dispatch = _GATE.frozen_dispatch(triggered_by="public", source_user_email=VISITOR)

    async def _go():
        try:
            await _GATE.enforce(world.agent, request_text=TEXT, requester=requester,
                                triggered_by="public", dispatch=dispatch)
        except _GATE.SkillApprovalRequired as e:
            return e.request_id
        raise AssertionError("expected an approval")
    return asyncio.run(_go())


@pytest.mark.parametrize("shell", [None, False, True], ids=["switch_absent", "switch_off", "switch_on"])
def test_a_visitors_request_is_lifted_only_while_visitors_have_no_shell(world, shell):
    """abilityai/trinity-enterprise#1624: the lift is for a request that would
    run without the shell. A visitor has the shell while the owner keeps
    `visitor_shell` on, so the owner's yes replays the request as the visitor;
    with the switch off, or never set (the default), it runs as the owner."""
    if shell is not None:
        db.set_guardrails_config(world.agent, {T.VISITOR_SHELL_KEY: shell})
    rid = _visitor_request(world)
    item = db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid)
    card = _GATE.card_view(item, viewer_email=EMAIL[OWNER], run_viewer=OWNER)
    record = _approve(world, rid)
    row = db.get_execution(record["dispatched_execution_id"])
    seen = (card["runs_as_approver"], row.triggered_by, row.source_user_email,
            T.turn_actor(db, world.agent, row.id))
    if shell:
        assert seen == (False, "public", VISITOR, (T.SHARE, T.VISITOR, None))
    else:
        assert seen == (True, "approved_action", None, (T.OWNER, None, None))
        assert int(row.source_user_id) == world.ids[OWNER]


def test_a_seated_persons_request_keeps_the_lift(world, monkeypatch):
    """A seated person's turn has the shell, yet its key reaches no owner-tier
    route (trinity-enterprise#1318), so the owner's yes still runs it as the
    owner, whatever `visitor_shell` says."""
    # Whatever provider was registered comes back at teardown.
    monkeypatch.setattr(T, "_seat_reach_provider", T._seat_reach_provider)
    T.register_seat_reach_provider(lambda _db, user_id, agent_name, *_: (
        int(user_id), agent_name) == (world.ids[MATE], world.agent))
    db.set_guardrails_config(world.agent, {T.VISITOR_SHELL_KEY: True})
    rid = _workspace_request(world)
    record = db.get_gate_request(rid)
    frozen = record.get("dispatch") or {}
    assert T.turn_actor(db, world.agent, execution=_GATE._replay_actor(record, frozen))[1] == T.SEAT
    record = _approve(world, rid)
    row = db.get_execution(record["dispatched_execution_id"])
    assert row.triggered_by == "approved_action"
    assert int(row.source_user_id) == world.ids[OWNER]
