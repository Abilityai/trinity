"""trinity-enterprise#1437 — an approved gated run of a schedule keeps its
creator's tier.

A schedule's run is rated by the schedule's creator (#4281): a schedule a shared
person created runs without the shell. When that run is held by a skill gate
and approved, the replay was created with no schedule (`schedule_id` was left
out of the frozen request and the row writer stamps `__manual__`), and a
personless `schedule` row with no schedule rates as an owner-configured turn:
OWNER, with the shell, whoever approved — a seated approver who is not the
owner, or the creator themselves when they hold the seat. The frozen request now
keeps the schedule and the replay row carries it, so the replay is rated by the
creator again; and an approval by the agent's owner or an admin, which runs it
as their own turn, still sees that the replay would have had no shell.

Real database, the real execute_task gate backstop, real enforce, ask sink,
resolve and _dispatch_approved. Stubbed: the gate map, the in-container
fingerprint read, capacity and the background run.
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db_harness import db_backend, run as _hrun  # noqa: E402,F401

import services.ask_service as _ASK  # noqa: E402
import services.operator_queue_service as _OQS  # noqa: E402
import services.role_addressing as _ROLES  # noqa: E402
import services.skill_gate_service as _GATE  # noqa: E402
import services.task_execution_service as _TES  # noqa: E402
from database import db  # noqa: E402
from db_models import ScheduleCreate, UserCreate  # noqa: E402
from models import User  # noqa: E402
from services import turn_tier_service as T  # noqa: E402
from services.rate_limiter import RateLimitResult  # noqa: E402

pytestmark = pytest.mark.unit

OWNER, MATE = "zq1437s-owner", "zq1437s-mate"
EMAIL = {OWNER: f"{OWNER}@example.com", MATE: f"{MATE}@example.com"}
MESSAGE = "/pay-invoice 100 EUR"
_BACKSTOP_FIELDS = ("source_user_id", "source_user_email", "source_agent_name", "source_mcp_key_id",
                    "source_mcp_key_name", "model", "timeout_seconds", "allowed_tools",
                    "subscription_id", "chain_depth", "source_channel", "source_channel_chat_id",
                    "source_channel_thread", "source_channel_client")


@pytest.fixture
def world(db_backend, monkeypatch):
    import services.capacity_manager as _CM
    import services.chat_execution_service as _CE
    import services.platform_audit_service as _AUDIT

    agent = f"zq1437s-{uuid.uuid4().hex[:8]}"
    db.create_user(UserCreate(username=OWNER, role="operator", email=EMAIL[OWNER]))
    db.create_user(UserCreate(username=MATE, role="user", email=EMAIL[MATE]))
    db.register_agent_owner(agent, OWNER)
    db.share_agent(agent, OWNER, EMAIL[MATE])
    ids = {u: db.get_user_by_username(u)["id"] for u in (OWNER, MATE)}
    schedule = db.create_schedule(agent, MATE, ScheduleCreate(
        name="Nightly invoices", cron_expression="0 3 * * *", message=MESSAGE))

    class _Audit:
        async def log(self, **kw):
            return "evt"

    class _WS:
        async def broadcast(self, message):
            pass

    class _Cap:
        async def acquire(self, **kw):
            return SimpleNamespace(state="admitted", queue_position=None)

    async def _read(agent_name, names):
        return {n: {"fingerprint": "fp-1", "kind": "own"} for n in names}

    async def _run_async_task(**kw):
        pass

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
    return SimpleNamespace(agent=agent, ids=ids, schedule=schedule)


def _held_schedule_fire(world) -> str:
    """The schedule fires (the scheduler's own row) and the gate backstop holds
    it — the path `execute_task` takes for every scheduled run."""
    fire = db.create_schedule_execution(world.schedule.id, world.agent, MESSAGE, triggered_by="schedule")
    assert T.turn_actor(db, world.agent, fire.id) == (T.SHARE, T.PERSON, world.ids[MATE])
    with pytest.raises(_GATE.SkillApprovalRequired) as held:
        asyncio.run(_TES.TaskExecutionService()._skill_gate_backstop(
            agent_name=world.agent, message=MESSAGE, request_text=None, triggered_by="schedule",
            execution_id=fire.id, fields={k: None for k in _BACKSTOP_FIELDS},
            schedule_context={"schedule_id": world.schedule.id, "name": world.schedule.name}))
    return held.value.request_id


def _approve(world, rid, by) -> str:
    row = db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid)
    _hrun("UPDATE operator_queue SET resolved_to = :r WHERE id = :i",
          r=json.dumps([EMAIL[OWNER], EMAIL[MATE]]), i=row["id"])
    row = db.get_operator_queue_item(row["id"])
    user = User(id=world.ids[by], username=by, email=EMAIL[by], role="operator")
    _ASK.answer(row, response=_GATE.APPROVE, response_text=None,
                actor=_ASK.Actor(email=EMAIL[by], user=user), responded_by_id=str(world.ids[by]))
    assert asyncio.run(_GATE.resolve(rid)) == "dispatched"
    return db.get_gate_request(rid)["dispatched_execution_id"]


def test_a_seated_approvers_yes_replays_a_shared_persons_schedule_at_its_creators_tier(world):
    """The schedule's creator holds the approver seat and approves its own run:
    the replay must not become an owner-tier turn."""
    run_id = _approve(world, _held_schedule_fire(world), by=MATE)
    row = db.get_execution(run_id)
    assert row.schedule_id == world.schedule.id
    assert T.turn_actor(db, world.agent, run_id) == (T.SHARE, T.PERSON, world.ids[MATE])
    tier, kind, _ = T.turn_actor(db, world.agent, run_id)
    assert T.shell_allowed(db, world.agent, tier, kind) is False


def test_the_owners_yes_on_that_schedule_runs_it_as_the_owner(world):
    """The owner's approval of a replay that would have had no shell is the
    approver's own turn (the first commit's rule, kept true for schedules)."""
    run_id = _approve(world, _held_schedule_fire(world), by=OWNER)
    row = db.get_execution(run_id)
    assert row.triggered_by == "approved_action"
    assert T.turn_actor(db, world.agent, run_id) == (T.OWNER, None, None)
