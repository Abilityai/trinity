"""A Docker stream lost while the script runs (trinity-enterprise#1549,
smaller item 1 of the first review on trinity#5252).

The exec was created and the script started; then the stream broke. The row
used to end "the script could not be started" — inviting a second run of
something that may already have acted — and no KILL was sent, so the script
ran on to its cap. Now the row says the connection was lost while it ran,
and the run's processes are killed. An exec that never got created keeps
"could not be started" (`test_1512_script_runner.py`).

Harness: the shared fake world of `test_1512_script_runner.py` (the exec argv
runs on this host); the stream yields once and then raises.
"""
from __future__ import annotations

import os
import sys

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@127.0.0.1:1/0")
os.environ.setdefault("SECRET_KEY", "test-secret")
sys.path.insert(0, os.path.dirname(__file__))

from test_1512_script_runner import (  # noqa: E402,F401 — shared fake world
    AGENT, EID, _call, _envelope, _run, _script, svc, world,
)

pytestmark = pytest.mark.unit


def test_a_stream_lost_mid_run_is_not_a_start_failure_and_kills_the_run(
        svc, world, tmp_path, monkeypatch):
    signals = []

    async def record_signal(container, script, execution_id):
        signals.append((container, script, execution_id))
        return 1
    monkeypatch.setattr(svc, "_signal", record_signal)

    def broken_stream(exec_id, stream, demux):
        world.log.append("started")
        yield b"partial\n", None
        raise ConnectionError("stream reset")
    monkeypatch.setattr(world_api(world), "exec_start", broken_stream)

    _run(svc, _call(svc, _script(tmp_path, "true\n")))
    env = _envelope(world)
    assert env.status == "failed"
    assert "could not be started" not in env.error
    assert "connection to the script was lost" in env.error
    assert (f"agent-{AGENT}", svc._KILL_SCRIPT, EID) in signals
    assert world.released == [(AGENT, EID)]


def world_api(world):
    from services import docker_service
    return docker_service.docker_client.api
