"""The script door reads a SETTLED exit code after the output stream ends (#1512).

A Docker daemon can answer an exec inspect with `Running: true` and
`ExitCode: null` for a moment after the exec's stream has closed. The door
waits a short, bounded time for the code to settle; a code that never settles
ends the run by name, never as a success and never as "exited None".
"""
from __future__ import annotations

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_1512_script_runner import (  # noqa: E402,F401 — shared fake world
    AGENT, EID, _call, _envelope, _run, _script, svc, world,
)
from test_1512_script_security_fixes import _install_api  # noqa: E402

pytestmark = pytest.mark.unit


class _LateCodeApi:
    """The stream ends, then the first `unsettled` inspects still say running."""

    def __init__(self, code, unsettled):
        self.code = code
        self.unsettled = unsettled
        self.ended = False
        self.inspects_after_end = 0

    def exec_create(self, cid, cmd, **kw):
        return {"Id": "late"}

    def exec_start(self, exec_id, stream, demux):
        yield b"out\n", None
        # The door's in-loop look runs at most every half second: wait past
        # its first look so the inspect after the end is the door's own read.
        time.sleep(0.2)
        self.ended = True

    def exec_inspect(self, exec_id):
        if not self.ended:
            return {"Running": True, "ExitCode": None}
        self.inspects_after_end += 1
        if self.unsettled is None or self.inspects_after_end <= self.unsettled:
            return {"Running": True, "ExitCode": None}
        return {"Running": False, "ExitCode": self.code}


@pytest.mark.parametrize("code,status", [(0, "success"), (3, "failed")])
def test_a_code_that_settles_late_is_the_code_recorded(svc, world, tmp_path, monkeypatch,
                                                         code, status):
    api = _LateCodeApi(code, unsettled=1)
    _install_api(monkeypatch, api)
    _run(svc, _call(svc, _script(tmp_path, "true\n")))
    env = _envelope(world)
    assert env.status == status
    assert world.script_runs[-1][1]["exit_code"] == code
    if code:
        assert env.error.startswith("script exited 3")
    assert world.released == [(AGENT, EID)]


def test_a_code_that_never_settles_fails_by_name_never_success(svc, world, tmp_path, monkeypatch):
    api = _LateCodeApi(0, unsettled=None)
    _install_api(monkeypatch, api)
    _run(svc, _call(svc, _script(tmp_path, "true\n")))
    env = _envelope(world)
    assert env.status == "failed"
    assert world.script_runs[-1][1]["exit_code"] is None
    assert env.error.startswith("script ended with no exit code")
    assert "None" not in env.error.splitlines()[0]
    assert world.released == [(AGENT, EID)]
