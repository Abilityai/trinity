"""Stopping a running script playbook is reported and recorded as a stop
(trinity-enterprise#1549, must-fix item 2 of the review on trinity#5252).

`terminate` used to claim the run's one terminal only after the cancel's kill
grace, so the run's own exit — the script ended by the TERM — always claimed
first:

  * same worker: the row ended `cancelled` (the run saw this worker's flag),
    but the route answered `already_finished`, with no cancel event and no
    terminate audit;
  * another worker: the flag is per process, so the run read its exit as a
    plain failure and the row ended `failed`, `script exited 143`.

Harness (`_ent1549_stop_world.py`): the exec argv and the `/proc` cancel
sweep run for real on this host, over the real SQLite file of this process.
The other-worker case starts a second Python process on that file — its
`_cancelled` and `_cancel_events` are not this process's, as on a two-worker
backend.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@127.0.0.1:1/0")
os.environ.setdefault("SECRET_KEY", "test-secret")

_HERE = os.path.dirname(os.path.abspath(__file__))
_BACKEND = os.path.abspath(os.path.join(_HERE, "..", "..", "src", "backend"))
for p in (_BACKEND, _HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import _ent1549_stop_world as world  # noqa: E402

pytestmark = pytest.mark.unit

AGENT = world.AGENT
# Short, so the test does not depend on how fast this machine is; long
# enough that, before the fix, the run's own exit always settled first.
GRACE_S = 1


def _sleeping_script(tmp_path):
    marker = tmp_path / "running"
    path = tmp_path / "run.sh"
    path.write_text(f"#!/bin/sh\ntouch {marker}\nexec sleep 30\n")
    os.chmod(path, 0o755)
    return str(path), marker


def _wait_for(marker, alive=lambda: True, timeout=30):
    deadline = time.monotonic() + timeout
    while not marker.exists():
        assert alive(), "the run ended before its script started"
        assert time.monotonic() < deadline, "the script never started"
        time.sleep(0.05)


@pytest.fixture
def setup(monkeypatch):
    from database import db
    from services import script_playbook_service as svc
    audits: list = []
    world.install(monkeypatch.setattr, audits)
    monkeypatch.setattr(svc, "KILL_GRACE_S", GRACE_S)
    row = db.create_task_execution(agent_name=AGENT, message="/nightly", triggered_by="schedule")
    return db, svc, row.id, audits


def test_a_stop_from_another_worker_ends_the_row_cancelled(setup, tmp_path):
    db, svc, eid, audits = setup
    script, marker = _sleeping_script(tmp_path)
    out = tmp_path / "other-worker.json"
    other = subprocess.Popen([sys.executable, os.path.join(_HERE, "_ent1549_stop_world.py"),
                              eid, script, str(out)], env=dict(os.environ),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        _wait_for(marker, alive=lambda: other.poll() is None)
        won = asyncio.run(svc.terminate(AGENT, eid))
        _stdout, stderr = other.communicate(timeout=60)
    finally:
        if other.poll() is None:
            other.kill()
    assert other.returncode == 0, stderr.decode()[-2000:]
    ran = json.loads(out.read_text())

    row = db.get_execution(eid)
    assert (row.status, row.error) == ("cancelled", "Execution cancelled by user")
    assert db.get_execution_script_run(eid)["terminal"] == "cancelled"
    assert won is True, "the stop's CANCELLED is the terminal that stands"
    # The run's own caller (that worker's /chat or /task) is answered with the
    # stop too, never its 143 exit.
    assert ran["status"] == "cancelled"
    # One finish row, written by the stop; none by the run that lost.
    finished = [a for a in audits + [tuple(a) for a in ran["audits"]]
                if a[0] == "script_run_finished"]
    assert finished == [("script_run_finished", eid, "cancelled")]


def test_a_stop_in_the_same_worker_is_answered_and_audited_as_a_stop(
        setup, tmp_path, monkeypatch):
    db, svc, eid, _audits = setup
    from services import agent_call_limiter
    from services import chat_execution_service as ce
    monkeypatch.setattr(ce, "_cancel_queued_if_queued", AsyncMock(return_value=None))
    monkeypatch.setattr(ce, "_cancel_pending_retry", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_call_limiter, "cancel_inflight", lambda *a, **k: None)
    monkeypatch.setattr(agent_call_limiter, "request_cross_worker_cancel",
                        AsyncMock(return_value=None))
    closed = AsyncMock()
    event = AsyncMock()
    ended = AsyncMock()
    monkeypatch.setattr(ce, "_close_dispatch_activity_cancelled", closed)
    monkeypatch.setattr(ce, "_record_cancel_event", event)
    monkeypatch.setattr(ce, "_audit_terminate_once", ended)

    script, marker = _sleeping_script(tmp_path)
    result = {}

    def run():
        result["r"] = asyncio.run(svc.run(AGENT, world.script_call(script), execution_id=eid,
                                          timeout_seconds=60))
    runner = threading.Thread(target=run)
    runner.start()
    try:
        _wait_for(marker, alive=runner.is_alive)
        answer = asyncio.run(ce.terminate_execution(name=AGENT, execution_id=eid,
                                                    task_execution_id=eid))
    finally:
        runner.join(timeout=60)
    assert not runner.is_alive()

    assert answer == {"status": "terminated", "execution_id": eid}
    event.assert_awaited_once()
    ended.assert_awaited_once()
    assert ended.await_args.args[-1] == "terminated"
    closed.assert_awaited_once_with(eid, True)
    assert db.get_execution(eid).status == "cancelled"
    assert str(getattr(result["r"].status, "value", result["r"].status)) == "cancelled"
