"""abilityai/trinity-enterprise#1916: the image build proves the pinned CLI keeps
file mentions off (`docker/base-image/hooks/file-mentions-smoke.py`).

The build is the proof. This file runs the smoke's verdict, so a run that proved
nothing can never pass, and pins that the build runs it.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_BASE = _ROOT / "docker" / "base-image"
if str(_ROOT / "src" / "backend") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src" / "backend"))

pytestmark = pytest.mark.unit

_spec = importlib.util.spec_from_file_location("_test1916_smoke", _BASE / "hooks" / "file-mentions-smoke.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)

OUT = "Not logged in · Please run /login\n"
CLOSED = '{"type":"user","message":{"content":"SMOKE-BODY"}}\n'
OPENED = CLOSED + '{"type":"attachment","attachment":{"type":"file","content":"' + S.TOKEN + '"}}\n'


def _judge(transcript, *, mentions_on=False, opens=True, rc=1, output=OUT):
    return S.judge("a mention", mentions_on, opens, rc, output, transcript)


def test_off_and_not_opened_passes_and_so_does_a_control_that_opened():
    assert _judge(CLOSED) == []
    assert _judge(OPENED, mentions_on=True) == []
    assert _judge(CLOSED, mentions_on=True, opens=False) == []


def test_an_opened_file_fails():
    assert "THE FILE WAS OPENED" in _judge(OPENED)[0]
    assert "THE FILE WAS OPENED" in _judge(OPENED, mentions_on=True, opens=False)[0]


def test_a_control_that_opened_nothing_fails():
    assert "cannot see one opened" in _judge(CLOSED, mentions_on=True)[0]


@pytest.mark.parametrize("mentions_on", [True, False])
@pytest.mark.parametrize("kw", [
    dict(transcript=None),
    dict(transcript=""),
    dict(transcript='{"type":"user"}\n'),
    dict(transcript=CLOSED, rc=0, output="hello"),
    dict(transcript=CLOSED, rc="timeout", output="no exit"),
    dict(transcript=CLOSED, output="another error"),
])
def test_a_run_that_proved_nothing_fails_both_ways(mentions_on, kw):
    assert "nothing was proved" in _judge(mentions_on=mentions_on, **kw)[0]


def test_the_escaped_cases_are_what_the_backend_writes():
    from services.file_mentions import without_mentions

    raw = [message for _label, message, opens in S.CASES if opens and "@" in message]
    assert [without_mentions(m) for m in raw] == [m for _label, m, opens in S.CASES if not opens]


def test_the_argument_is_the_agent_servers_own():
    from agent_server.services import _runtime_config as C

    args = S.load_settings_args(str(_BASE / "agent_server" / "services" / "_runtime_config.py"))
    assert args == {on: list(C.turn_settings_args(on)) for on in (True, False)}
    assert args[True] != args[False]
    assert S.SWITCH in C.FILE_MENTIONS_OFF_ENV
    assert S.RUNTIME_CONFIG == "/app/agent_server/services/_runtime_config.py"


def test_the_image_build_runs_it_as_root_after_the_agent_server_is_in_place():
    text = "\n".join(x for x in (_BASE / "Dockerfile").read_text().splitlines()
                     if not x.lstrip().startswith("#"))
    ins = [x.strip() for x in re.sub(r"\\\n", " ", text).splitlines() if x.strip()]
    path = "/opt/trinity/hooks/file-mentions-smoke.py"
    copy = ins.index(f"COPY ./hooks/file-mentions-smoke.py {path}")
    run = next(i for i, x in enumerate(ins) if x.startswith(f"RUN /usr/local/bin/python3 -I -S {path}"))
    assert ins.index("COPY --chown=developer:developer ./agent_server /app/agent_server") < run
    assert copy < run
    assert [x for x in ins[:run] if x.startswith("USER ")][-1] == "USER root"
    # `&&`, so a failed check fails the step before the script is removed.
    assert re.search(rf"{re.escape(path)}\s+&&\s+rm -f {re.escape(path)}$", ins[run])
