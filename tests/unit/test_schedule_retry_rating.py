"""A retry of a schedule's run is rated as that schedule's own run.

RETRY-001 makes each retry a new row that copies the attribution of the run it
retries (#1970), the person who pressed Run now included. That person is a
record of who started the first attempt, not whose access the retry has: a
retry is rated by the schedule's creator rule, like the schedule's own runs,
however it was armed (after the failure, or again after a scheduler restart),
and whatever the schedule holds by then.

Two halves:

* the rating rule, over the spec'd `_turn_tier_world.World`, through every
  helper that branches on the row's person (`turn_actor`, `turn_person`,
  `run_schedule`, `schedule_backed_run_tier`, `turn_schedule_detail`);
* the real scheduler retry paths (`_maybe_schedule_retry` and
  `_recover_pending_retries`, each into `_execute_retry`), whose created row is
  then rated by the real `turn_actor`.
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_UNIT = Path(__file__).resolve().parent
_REPO = _UNIT.parents[1]
_BACKEND = _REPO / "src" / "backend"
for _p in (str(_BACKEND), str(_UNIT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
# `src.scheduler` resolves only with the repo root on sys.path; appended, never
# inserted, so it cannot shadow the conftest-managed backend entries.
if str(_REPO) not in sys.path:
    sys.path.append(str(_REPO))

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")

from _turn_tier_world import ADMIN_ID, AGENT, MATE_ID, OWNER_ID, World  # noqa: E402

pytestmark = pytest.mark.unit

OWNER_ROW = ("owner", None, None)
MATE_ROW = ("share", "person", MATE_ID)


def _row(*, sid, uid, trigger="retry", email=None):
    return SimpleNamespace(id="e1", agent_name=AGENT, schedule_id=sid, source_user_id=uid,
                           source_user_email=email, triggered_by=trigger, source_channel=None,
                           source_matched_user_id=None, continues_execution_id=None)


# (row id, schedule, person on the row, rating, turn_person)
RETRIES = [
    ("mate-schedule/owner-started", "s-mate", OWNER_ID, MATE_ROW, MATE_ID),
    ("mate-schedule/admin-started", "s-mate", ADMIN_ID, MATE_ROW, MATE_ID),
    ("mate-schedule/cron-started", "s-mate", None, MATE_ROW, MATE_ID),
    ("owner-schedule/owner-started", "s-owner", OWNER_ID, OWNER_ROW, OWNER_ID),
    ("owner-schedule/mate-on-row", "s-owner", MATE_ID, OWNER_ROW, OWNER_ID),
    ("admin-schedule/owner-started", "s-admin", OWNER_ID, OWNER_ROW, ADMIN_ID),
    ("no-recorded-creator/owner-started", "s-none", OWNER_ID, OWNER_ROW, None),
    # A schedule that cannot be read fails closed, as for its other runs (#4281).
    ("unreadable-schedule/owner-started", "s-deleted", OWNER_ID, ("share", "person", None), None),
]


@pytest.mark.parametrize("sid, uid, rating, person", [r[1:] for r in RETRIES],
                         ids=[r[0] for r in RETRIES])
def test_a_retry_is_rated_by_its_schedule_not_by_the_person_on_the_row(sid, uid, rating, person):
    from services import turn_tier_service as t
    row = _row(sid=sid, uid=uid, email="olga@example.com" if uid else None)
    db = World(executions={"e1": row})
    assert t.turn_actor(db, AGENT, "e1") == rating
    assert t.turn_actor(db, AGENT, execution=row) == rating
    assert t.turn_person(db, AGENT, row) == person


def test_every_helper_reads_a_retry_as_a_schedule_run():
    from services import turn_tier_service as t
    row = _row(sid="s-mate", uid=OWNER_ID)
    db = World(executions={"e1": row})
    is_run, schedule = t.run_schedule(db, AGENT, row)
    assert is_run is True and schedule.id == "s-mate"
    rated = t.schedule_backed_run_tier(db, AGENT, row)
    assert (rated.tier, rated.kind, rated.creator_id) == ("share", "person", MATE_ID)
    detail = t.turn_schedule_detail(db, AGENT, row, "share")
    assert detail["cause"] == t.CREATOR_NOT_OWNER_TIER
    assert detail["schedule"] == "brief s-mate"
    assert detail["remedy"] == t.REMEDY_TAKE_OVER
    assert t.shell_allowed(db, AGENT, *t.turn_actor(db, AGENT, execution=row)[:2]) is False


@pytest.mark.parametrize("uid", [OWNER_ID, ADMIN_ID, None], ids=["owner-started", "admin-started", "cron-started"])
def test_a_retry_is_its_schedule_creators_own_turn_when_they_answer_its_ask(uid):
    """Whose own turn a retry is, for an answer to an ask it raised
    (`is_own_turn`), follows the same rule as its rating: the schedule's
    creator's, whoever started the first attempt."""
    from services import turn_tier_service as t
    row = _row(sid="s-mate", uid=uid)
    db = World(executions={"e1": row})
    assert t.is_own_turn(db, AGENT, row, MATE_ID) is True
    for other in (OWNER_ID, ADMIN_ID):
        assert t.is_own_turn(db, AGENT, row, other) is False


def test_the_run_now_row_itself_still_has_the_person_who_started_it():
    """The rule is about the retry. The first run of a reviewed Run now keeps
    the access of the person who started it (security.md, #4281)."""
    from services import turn_tier_service as t
    row = _row(sid="s-mate", uid=OWNER_ID, trigger="manual")
    db = World(executions={"e1": row})
    assert t.turn_actor(db, AGENT, execution=row) == OWNER_ROW
    assert t.run_schedule(db, AGENT, row) == (False, None)


def test_a_retry_row_with_no_schedule_is_rated_by_its_person():
    """Nothing to rate it by but the person; unchanged."""
    from services import turn_tier_service as t
    for sid in (None, "", "__manual__"):
        row = _row(sid=sid, uid=OWNER_ID)
        assert t.turn_actor(World(executions={"e1": row}), AGENT, execution=row) == OWNER_ROW
        row = _row(sid=sid, uid=MATE_ID)
        assert t.turn_actor(World(executions={"e1": row}), AGENT, execution=row) == MATE_ROW


# ---- through the real scheduler retry paths ------------------------------------------------

FIRST = "Summarise the open tickets."
LATER = "A different prompt saved after the run started."


def _scheduler():
    import src.scheduler.service as ssvc
    svc = object.__new__(ssvc.SchedulerService)
    svc.db = MagicMock()
    svc.scheduler = MagicMock()
    svc._call_backend_execute_task = AsyncMock(return_value={"status": "dispatched"})
    return ssvc, svc


def _schedule(message):
    return SimpleNamespace(id="s-mate", agent_name=AGENT, name="brief", enabled=True, message=message,
                           owner_id=MATE_ID, max_retries=3, retry_delay_seconds=30, timeout_seconds=None,
                           model=None, allowed_tools=None, deliver_to_workspace_email=None)


def _first_run(status):
    return SimpleNamespace(id="orig", schedule_id="s-mate", status=status, error="HTTP 500",
                           attempt_number=1, retry_scheduled_at=datetime.utcnow() - timedelta(seconds=5),
                           triggered_by="manual", source_user_id=OWNER_ID,
                           source_user_email="olga@example.com", source_agent_name=None,
                           source_mcp_key_id=None, source_mcp_key_name=None, chain_depth=None, run_context=None,
                           message=FIRST)


def _run_the_armed_retry(ssvc, svc, first):
    created = {}
    svc.db.get_execution.return_value = SimpleNamespace(**{**vars(first),
                                                           "status": ssvc.ExecutionStatus.PENDING_RETRY})
    svc.db.get_original_execution_id.return_value = "orig"
    svc.db.create_execution.side_effect = lambda **kw: (created.update(kw), SimpleNamespace(id="r1"))[1]
    kwargs = svc.scheduler.add_job.call_args.kwargs["kwargs"]
    asyncio.run(svc._execute_retry(**kwargs))
    return created


def _rated(created):
    from services import turn_tier_service as t
    row = _row(sid=created["schedule_id"], uid=created["source_user_id"],
               email=created.get("source_user_email"))
    return t.turn_actor(World(executions={"e1": row}), AGENT, execution=row)


def test_a_retry_armed_after_a_failure_has_the_schedules_access():
    ssvc, svc = _scheduler()
    svc.db.get_schedule.return_value = _schedule(LATER)
    first = _first_run(ssvc.ExecutionStatus.FAILED)
    asyncio.run(svc._maybe_schedule_retry(first, "HTTP 500"))
    created = _run_the_armed_retry(ssvc, svc, first)
    # The row still names who started the first run, as attribution.
    assert created["triggered_by"] == "retry"
    assert created["source_user_id"] == OWNER_ID
    assert _rated(created) == MATE_ROW


def test_a_retry_re_armed_after_a_restart_has_the_schedules_access():
    ssvc, svc = _scheduler()
    first = _first_run(ssvc.ExecutionStatus.PENDING_RETRY)
    svc.db.get_pending_retries.return_value = [first]
    svc.db.get_schedule.return_value = _schedule(LATER)
    svc._recover_pending_retries()
    created = _run_the_armed_retry(ssvc, svc, first)
    assert created["source_user_id"] == OWNER_ID
    assert _rated(created) == MATE_ROW
