"""Regression tests for #5224: runs started from a visitor turn keep visitor/share tier."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_UNIT = Path(__file__).resolve().parent
_BACKEND = _UNIT.parents[1] / "src" / "backend"
for _p in (str(_BACKEND), str(_UNIT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _turn_tier_world import AGENT, MATE_ID, OWNER_ID, USERS, World
from services import chat_execution_service as ces
from services import turn_tier_service as T
from services import visitor_shell_alerts

pytestmark = pytest.mark.unit


class _LedgerWorld(World):
    """Spec'd `World` adding running-turn ledger tracking for dispatch attribution tests."""

    def __init__(self, *, running_ids=(), **kw):
        super().__init__(**kw)
        self._running_ids = set(running_ids)

    def get_running_turn_attribution(self, agent_name):
        self._count("get_running_turn_attribution")
        return [
            row
            for eid, row in self._executions.items()
            if eid in self._running_ids and getattr(row, "agent_name", None) == agent_name
        ]


def _agent_key(acting_id=None, *, scope="agent", key_id="key-5224"):
    _, username, _, email = USERS[OWNER_ID]
    return SimpleNamespace(
        id=OWNER_ID,
        username=username,
        email=email,
        role="user",
        agent_name=AGENT,
        mcp_scope=scope,
        mcp_key_id=key_id,
        mcp_key_name="agent-key",
        _acting_execution_id=acting_id,
    )


def _exec_row(
    eid: str,
    *,
    uid=None,
    sid=None,
    trigger="manual",
    mcp_key_id=None,
    status="running",
):
    return SimpleNamespace(
        id=eid,
        agent_name=AGENT,
        source_user_id=uid,
        schedule_id=sid,
        triggered_by=trigger,
        source_channel=None,
        source_user_email=None,
        source_agent_name=None,
        continues_execution_id=None,
        source_mcp_key_id=mcp_key_id,
        source_matched_user_id=None,
        status=status,
    )


def test_manual_row_with_mcp_key_and_no_user_is_not_owner():
    """Invariant: a userless `manual` row carrying an MCP key rates fail-closed (`share/person`), never `owner`."""
    row = _exec_row("e-child", uid=None, trigger="manual", mcp_key_id="key-5224")
    db = _LedgerWorld(executions={"e-child": row})
    actor = T.turn_actor(db, AGENT, "e-child")
    assert actor == (T.SHARE, T.PERSON, None)
    assert T.restricts_standing_work(db, AGENT, actor[0], actor[1]) is True
    assert T.shell_allowed(db, AGENT, actor[0], actor[1]) is False


@pytest.mark.parametrize(
    "sid,expected",
    [
        ("s-owner", (T.OWNER, None, None)),
        ("s-mate", (T.SHARE, T.PERSON, MATE_ID)),
    ],
)
def test_schedule_backed_manual_run_keeps_schedule_creator_tier(sid, expected):
    """Invariant: 'Run now' schedule rows (`schedule_id` set) still rate by the schedule's creator."""
    row = _exec_row("e-run-now", uid=None, sid=sid, trigger="manual", mcp_key_id="key-5224")
    db = _LedgerWorld(executions={"e-run-now": row})
    assert T.turn_actor(db, AGENT, "e-run-now") == expected


def test_manual_row_without_mcp_key_or_with_owner_user_keeps_owner_tier():
    """Backward compatibility: UI manual runs (`source_user_id=OWNER_ID`) and legacy key-less rows remain owner."""
    ui_row = _exec_row("e-ui", uid=OWNER_ID, trigger="manual", mcp_key_id=None)
    legacy_row = _exec_row("e-legacy", uid=None, trigger="manual", mcp_key_id=None)
    db = _LedgerWorld(executions={"e-ui": ui_row, "e-legacy": legacy_row})
    assert T.turn_actor(db, AGENT, "e-ui") == (T.OWNER, None, None)
    assert T.turn_actor(db, AGENT, "e-legacy") == (T.OWNER, None, None)


@pytest.mark.parametrize("header", ["e-visitor", None, "manual", "e-owner-live"])
@pytest.mark.parametrize("endpoint", ["task", "chat"])
def test_dispatched_task_or_chat_from_visitor_turn_stays_restricted_after_turn_ends(header, endpoint):
    """Invariant (#5224): `/task` and `/chat` started from a visitor turn (header, no-header,
    `manual`, or spoofed owner turn) record no user and stay blocked from standing work after exit."""
    visitor = _exec_row("e-visitor", uid=None, trigger="slack")
    owner_live = _exec_row("e-owner-live", uid=OWNER_ID, trigger="user")
    db = _LedgerWorld(
        executions={"e-visitor": visitor, "e-owner-live": owner_live},
        running_ids={"e-visitor", "e-owner-live"},
    )
    principal = _agent_key(header)

    origin_uid = T.turn_origin_user_id(db, principal)
    origin_email = T.turn_origin_email(db, principal, "olga@example.com")
    assert origin_uid is None
    assert origin_email is None

    triggered_by = (
        ces.derive_source_and_trigger(
            name=AGENT,
            x_source_agent=None,
            x_via_mcp=None,
            x_event_trigger=None,
            x_internal_secret=None,
            current_user=principal,
        ).triggered_by
        if endpoint == "task"
        else "chat"
    )
    child = _exec_row(
        "e-child",
        uid=origin_uid,
        trigger=triggered_by,
        mcp_key_id=principal.mcp_key_id,
    )
    db._executions["e-child"] = child
    # Even after the visitor turn finishes and leaves the running ledger:
    db._running_ids.discard("e-visitor")

    actor = T.turn_actor(db, AGENT, "e-child")
    assert actor == (T.SHARE, T.PERSON, None)
    assert T.restricts_standing_work(db, AGENT, actor[0], actor[1]) is True


@pytest.mark.parametrize("header", [None, "manual", "e-owner-live"])
def test_headerless_dispatch_clamps_to_single_running_shared_person(header):
    """Invariant: while a single shared-person turn runs, omitting the header narrows to that person."""
    mate = _exec_row("e-mate", uid=MATE_ID, trigger="user")
    owner_live = _exec_row("e-owner-live", uid=OWNER_ID, trigger="user")
    db = _LedgerWorld(
        executions={"e-mate": mate, "e-owner-live": owner_live},
        running_ids={"e-mate", "e-owner-live"},
    )
    principal = _agent_key(header)
    assert T.turn_origin_user_id(db, principal) == MATE_ID
    assert T.turn_origin_email(db, principal, "olga@example.com") == "mate@example.com"


def test_headerless_dispatch_fails_closed_on_concurrent_restricted_turns_and_ledger_error():
    """Invariant: mixed restricted turns or unreadable ledger fail closed (`None`) rather than owner."""
    visitor = _exec_row("e-visitor", uid=None, trigger="slack")
    mate = _exec_row("e-mate", uid=MATE_ID, trigger="user")
    overlap_db = _LedgerWorld(
        executions={"e-visitor": visitor, "e-mate": mate},
        running_ids={"e-visitor", "e-mate"},
    )
    assert T.turn_origin_user_id(overlap_db, _agent_key(None)) is None
    assert T.turn_origin_email(overlap_db, _agent_key(None), "olga@example.com") is None

    broken_db = _LedgerWorld(fail_after={"get_running_turn_attribution": 0})
    assert T.turn_origin_user_id(broken_db, _agent_key(None)) is None
    assert T.turn_origin_email(broken_db, _agent_key(None), "olga@example.com") is None


def test_owner_turn_or_idle_dispatches_as_owner_and_user_key_unaffected():
    """Backward compatibility: idle agent, owner-only running turns, and `user`-scoped keys stay owner."""
    owner_live = _exec_row("e-owner-live", uid=OWNER_ID, trigger="user")
    db = _LedgerWorld(executions={"e-owner-live": owner_live}, running_ids={"e-owner-live"})
    for header in (None, "manual", "e-owner-live"):
        p = _agent_key(header)
        assert T.turn_origin_user_id(db, p) == OWNER_ID
        assert T.turn_origin_email(db, p, "olga@example.com") == "olga@example.com"

    # Even while a visitor turn runs, a user-scoped key belongs to that person directly.
    visitor = _exec_row("e-visitor", uid=None, trigger="slack")
    db._executions["e-visitor"] = visitor
    db._running_ids.add("e-visitor")
    user_key = _agent_key("e-visitor", scope="user")
    assert T.turn_origin_user_id(db, user_key) == OWNER_ID


def test_visitor_shell_known_limit_copy_keeps_only_background_process_warning():
    """Acceptance criterion (#5224): alert & docs reflect that runs on the agent are closed (#1669 left)."""
    assert "a run it starts" not in visitor_shell_alerts.QUESTION
    assert "process" in visitor_shell_alerts.QUESTION
    guide = (_UNIT.parents[1] / "docs" / "user-docs" / "agents" / "agent-guardrails.md").read_text(encoding="utf-8")
    assert "or a run it starts on the agent" not in guide


@pytest.mark.parametrize("send_header", [True, False], ids=["header", "no-header"])
def test_real_db_dispatch_and_standing_work_route_refusal(send_header):
    """End-to-end DB + FastAPI auth fence: `/task` dispatch from a visitor turn (header or
    no-header) stays `standing_work_refused` on `POST /schedules` even after the visitor exits."""
    import uuid
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    import dependencies as dep
    from database import db
    from db.write_params import TaskExecutionFields
    from db_models import UserCreate
    from models import ParallelTaskRequest
    from routers import schedules as schedules_router

    owner_name = f"u5224-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=owner_name, email=owner_name, role="creator", password="x"))
    agent_name = f"a5224-{uuid.uuid4().hex[:8]}"
    assert db.register_agent_owner(agent_name, owner_name)
    assert db.set_guardrails_config(agent_name, {"visitor_shell": True})
    key = db.create_agent_mcp_api_key(agent_name, owner_name).api_key

    visitor_id = db.create_task_execution(agent_name, "hi", "slack", TaskExecutionFields()).id
    app = FastAPI()
    app.include_router(schedules_router.router)

    @app.post("/dispatch/{name}")
    async def _dispatch(name: str, current_user=Depends(dep.get_current_user)):
        derived = ces.derive_source_and_trigger(
            name=name,
            x_source_agent=None,
            x_via_mcp=None,
            x_event_trigger=None,
            x_internal_secret=None,
            current_user=current_user,
        )
        eid, *_ = await ces.create_task_execution_and_activities(
            request=ParallelTaskRequest(message="schedule later"),
            name=name,
            current_user=current_user,
            x_source_agent=None,
            triggered_by=derived.triggered_by,
            is_self_task=derived.is_self_task,
            idem=SimpleNamespace(enabled=False, replay=False),
        )
        return {"execution_id": eid}

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {key}"}
    if send_header:
        headers["X-Trinity-Execution-Id"] = visitor_id
    resp = client.post(f"/dispatch/{agent_name}", headers=headers)
    assert resp.status_code == 200, resp.text
    child_id = resp.json()["execution_id"]

    assert db.get_execution(child_id).triggered_by == "manual"
    assert T.turn_actor(db, agent_name, child_id) == (T.SHARE, T.PERSON, None)

    sched_body = {"name": f"s-{uuid.uuid4().hex[:6]}", "cron_expression": "0 9 * * 1", "message": "x"}
    for active in (True, False):
        if not active:
            assert db.update_execution_status(visitor_id, "success")
        refusal = client.post(
            f"/api/agents/{agent_name}/schedules",
            headers={"Authorization": f"Bearer {key}", "X-Trinity-Execution-Id": child_id},
            json=sched_body,
        )
        assert refusal.status_code == 403, refusal.text
        assert refusal.json()["detail"]["code"] == dep.STANDING_WORK_REFUSED_CODE
