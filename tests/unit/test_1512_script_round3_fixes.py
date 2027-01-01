"""Round-3 review fixes for script playbooks (#1512): R1–R4.

Each test is the reviewer's probe, on the fake world of
`test_1512_script_runner.py` or on the runner's own pieces.
"""
from __future__ import annotations

import os
import sys
import threading
import time

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@127.0.0.1:1/0")
os.environ.setdefault("SECRET_KEY", "test-secret")
sys.path.insert(0, os.path.dirname(__file__))

from test_1512_script_runner import (  # noqa: E402,F401 — shared fake world
    AGENT, EID, _call, _run, _script, svc, world,
)
from test_1512_script_security_fixes import _install_api  # noqa: E402

pytestmark = pytest.mark.unit


class _UnfindableWriterApi:
    """The script ended, but a child the KILL sweep cannot find (cleared
    environment) writes every 10 ms; the stream never ends on its own."""

    def __init__(self):
        self.stop = threading.Event()
        self.yielded = 0

    def exec_create(self, cid, cmd, **kw):
        return {"Id": "unfindable"}

    def exec_start(self, exec_id, stream, demux):
        t0 = time.monotonic()
        while not self.stop.is_set() and time.monotonic() - t0 < 30:
            self.yielded += 1
            yield b"y" * 4096, None
            time.sleep(0.01)

    def exec_inspect(self, exec_id):
        return {"Running": False, "ExitCode": 0}


def _readers():
    return [t for t in threading.enumerate() if t.name == "script-read" and t.is_alive()]


class TestR1ReaderDoesNotOutliveTheRunner:
    def test_the_reader_stops_taking_output_once_the_runner_left(
            self, svc, world, tmp_path, monkeypatch):
        monkeypatch.setattr(svc, "KILL_GRACE_S", 0)
        monkeypatch.setattr(svc, "_READ_SLACK_S", 0)
        api = _UnfindableWriterApi()
        _install_api(monkeypatch, api)

        async def sweep(container, script, *params):
            return {"exit_code": 0, "output": "0"}  # the sweep finds nothing
        monkeypatch.setattr(svc, "_exec", sweep)
        before = set(_readers())
        try:
            _run(svc, _call(svc, _script(tmp_path, "true\n")), timeout_seconds=1)
            # Bound: within 2 s of the run returning the reader has ended,
            # and it took at most one more chunk after that.
            deadline = time.monotonic() + 2
            while (set(_readers()) - before) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not (set(_readers()) - before), "the reader outlived the runner"
            taken = api.yielded
            time.sleep(0.3)
            assert api.yielded <= taken + 1, "the reader still takes output"
        finally:
            api.stop.set()


class TestR2ShapeSplitTokenUnderTheCut:
    def test_a_token_known_only_by_shape_split_by_the_buffer_never_comes_back(self, svc):
        """The reviewer's probe: hundreds of token-shaped strings before the
        buffer's end, one more split by it, no value list. Redacting the whole
        ones shortens the text, so the split one's head slides under the cap."""
        cap = 10_000
        c = svc._Capped(cap)
        tokens = [f"ghp_{i:06d}" + "a1B2c3D4e5" * 3 for i in range(400)]  # 40 chars each
        c.add(" ".join(tokens).encode() + b" ")
        buf_end = cap + c.LOOKAHEAD
        split = tokens[buf_end // 41]
        assert 0 < buf_end % 41 < 40, "the buffer's end splits a token"
        text = c.text(svc._scrubber([]))
        assert "[output cut at" in text
        assert split[:16] not in text, "the split token's head came back"
        for t in tokens[:50]:
            assert t not in text

    def test_overrun_text_is_cut_back_to_the_last_newline(self, svc):
        """The last line the buffer's end split is dropped whole, even when
        it is longer than the fixed amount (and, review N1, within the
        look-ahead: 3035 characters of it are in the buffer)."""
        cap = 2000
        c = svc._Capped(cap)
        c.add(b"short\n" * 10 + b"x" * 3000 + b"\n" + b"Z" * 6000)
        text = c.text(svc._scrubber([]))
        assert "Z" not in text and text.startswith("short\n")
        assert "x" * 1000 in text

    def test_one_long_line_after_a_short_head_keeps_about_the_cap(self, svc):
        """Review N1, the reviewer's probe: `report follows` then one 400 KB
        line, no secret. The newline cut-back is bounded by the look-ahead,
        so healthy output that overran keeps about the cap, not 15 bytes."""
        import re
        cap = 262_144
        c = svc._Capped(cap)
        c.add(b"report follows\n" + b"j" * 400_000)
        text = c.text(svc._scrubber([]))
        m = re.search(r"\[output cut at (\d+) bytes\]$", text)
        assert m, text[-80:]
        assert int(m.group(1)) == cap, int(m.group(1))
        assert text.startswith("report follows\n" + "j" * 1000)


class TestR3CutMarkStatesBytesReturned:
    def test_the_mark_names_the_bytes_actually_returned(self, svc):
        """420 KB of plain output and a long known value (rendition 8000):
        the tail drop leaves fewer than `cap` bytes, and the mark says so."""
        import re
        cap = 262_144
        c = svc._Capped(cap)
        c.add(b"plain output line\n" * (420_000 // 18))
        scrub = svc._scrubber(["Q" * 6000])
        text = c.text(scrub)
        m = re.search(r"\[output cut at (\d+) bytes\]$", text)
        assert m, text[-80:]
        body = text[:m.start()]
        # The output bytes kept; the line break before the mark is the mark's.
        assert int(m.group(1)) in (len(body.encode("utf-8")), len(body.encode("utf-8")) - 1)
        assert int(m.group(1)) < cap


class TestR4OneFinishRow:
    def test_a_failed_terminal_write_marks_its_finish_row_on_the_record(
            self, svc, world, tmp_path, monkeypatch):
        from test_1512_script_review_fixes import _recording_finish
        world.apply_raises = RuntimeError("db down")
        finished = _recording_finish(svc, monkeypatch)
        with pytest.raises(RuntimeError):
            _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert [r for _e, _s, r in finished] == ["terminal_write_failed"]
        last = [rec for e, rec in world.script_runs if e == EID][-1]
        assert last.get("finished") == "terminal_write_failed"

    def test_restart_recovery_writes_no_second_finish_row(self, svc, monkeypatch):
        """The run's terminal write raised and its finish row
        (`terminal_write_failed`) was written; the row stayed non-terminal, so
        restart recovery wins the status write — and writes no second row."""
        from test_1512_script_security_fixes import TestS6bRestartAfterClaim
        finished = TestS6bRestartAfterClaim()._recover(svc, monkeypatch, {
            "playbook": "nightly", "script": "run.sh", "terminal": "success",
            "finished": "terminal_write_failed"})
        assert finished == []


class TestN2FinishMarkOnlyWhenWritten:
    def test_audit_finished_says_whether_the_row_was_written(self, svc, monkeypatch):
        import asyncio
        call = svc.ScriptCall(name="nightly", script="run.sh", path="", argv=())
        answers = iter(["evt-1", None])

        async def audit(event_type, action, agent_name, details):
            return next(answers)
        monkeypatch.setattr(svc, "_audit", audit)
        kw = dict(execution_id=EID, record={}, status="failed")
        assert asyncio.run(svc.audit_finished(AGENT, call, **kw)) is True
        assert asyncio.run(svc.audit_finished(AGENT, call, **kw)) is False

        async def raising(*a, **k):
            raise RuntimeError("audit down")
        monkeypatch.setattr(svc, "_audit", raising)
        assert asyncio.run(svc.audit_finished(AGENT, call, **kw)) is False

    def test_terminal_and_audit_write_both_failing_leave_one_row_to_recovery(
            self, svc, world, tmp_path, monkeypatch):
        """Review N2: the terminal write raises and the finish row is not
        written, but the record write after it succeeds. The record carries
        no finished mark, so restart recovery writes the run's one row."""
        world.apply_raises = RuntimeError("db down")
        tried = []

        async def not_written(agent, call, *, execution_id, record, status, reason=None):
            tried.append(reason)
            return False
        monkeypatch.setattr(svc, "audit_finished", not_written)
        with pytest.raises(RuntimeError):
            _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert tried == ["terminal_write_failed"]
        last = [rec for e, rec in world.script_runs if e == EID][-1]
        assert "finished" not in last, last
        from test_1512_script_security_fixes import TestS6bRestartAfterClaim
        finished = TestS6bRestartAfterClaim()._recover(svc, monkeypatch, dict(last))
        assert finished == [(EID, "failed", "backend_restart")]


class TestR4TerminateAFinishedRun:
    def test_ending_a_finished_run_answers_at_once(self, svc, monkeypatch):
        """The record already names a terminal and no run is registered in
        this worker: no grace."""
        import asyncio
        from database import db
        monkeypatch.setattr(svc, "KILL_GRACE_S", 5)
        sent = []

        async def sweep(container, script, *params):
            sent.append(script)
            return {"exit_code": 0, "output": "0"}
        monkeypatch.setattr(svc, "_exec", sweep)
        monkeypatch.setattr(db, "get_execution_script_run", lambda eid: {
            "playbook": "nightly", "script": "run.sh", "terminal": "success"}, raising=False)
        monkeypatch.setattr(db, "set_execution_script_run", lambda *a, **k: False, raising=False)
        monkeypatch.setattr(svc, "_standing_result", lambda eid, env: None)
        t0 = time.monotonic()
        try:
            assert asyncio.run(svc.terminate(AGENT, EID)) is False
        finally:
            svc._cancelled.discard(EID)
        assert time.monotonic() - t0 < 2
        assert svc._KILL_SCRIPT in sent, "the sweeps still run"
