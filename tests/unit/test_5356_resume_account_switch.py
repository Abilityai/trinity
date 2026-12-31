"""#5356: a turn that continues a conversation runs on whichever credential the
platform picked, and tells Claude Code so.

Since 2.1.341 `claude -p` stops before it continues a session that another
account or API key started, and since 2.1.348 before a subscription's session
continues on an API key. The platform does exactly that when a subscription is
refused: it sends the same turn again on another subscription or on the platform
API key. `--allow-account-switch` is the vendor's opt-out for both stops; the
environment variable is documented for the first one only.

The vendor is still rolling the stop out, and 2.1.355 did not stop in a lab with
two accounts and an API key. So the stand-in `claude` here stops the way the
changelog describes, and the runtime's own entry points run against it.
"""
from __future__ import annotations

import asyncio
import re
import sys
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_2958_chat_session_isolation import shim  # noqa: E402,F401

from agent_server.models import AuthOverride  # noqa: E402
from agent_server.services.claude_code import ClaudeCodeRuntime  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("no_orphan_sweep")]  # #5297

FLAG = "--allow-account-switch"
FIRST_CLI_WITH_THE_FLAG = (2, 1, 341)
_DOCKERFILE = Path(__file__).resolve().parents[2] / "docker" / "base-image" / "Dockerfile"

# Inserted before the stand-in's own resume handling. Each run records the
# credential it started a session on; a resume on another one stops.
_STOP = '''
_cred = os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or ""
_owners = os.path.join(proj, ".owners.json")
_known = json.load(open(_owners)) if os.path.exists(_owners) else {}
_sid = opt("--resume")
if _sid is None:
    _sid = opt("--session-id") or str(uuid.uuid4())
    if "--session-id" not in args:
        args += ["--session-id", _sid]
    _known[_sid] = _cred
    json.dump(_known, open(_owners, "w"))
elif _known.get(_sid) != _cred and "--allow-account-switch" not in args:
    sys.stderr.write("This session belongs to another account. To continue on the "
                     "current sign-in, add --allow-account-switch (same session)\\n")
    sys.exit(1)

persist = '''

SUB_A = AuthOverride(oauth_token="tok-a-5356")
SUB_B = AuthOverride(oauth_token="tok-b-5356")
KEY = AuthOverride(api_key="key-5356")


@pytest.fixture
def stopping_cli(shim):  # noqa: F811
    exe = shim.root / "bin" / "claude"
    src = exe.read_text()
    assert src.count("\npersist = ") == 1
    exe.write_text(src.replace("\npersist = ", _STOP, 1))
    return shim


def _own_chat(auth, session=None):
    _text, _log, metadata, _raw = asyncio.run(ClaudeCodeRuntime().execute(
        "hi", model="claude-sonnet-4-6", execution_id=f"exec-{uuid.uuid4().hex[:8]}", auth_override=auth))
    return metadata.session_id


def _person_chat(auth, session=None):
    _text, _log, metadata, _raw = asyncio.run(ClaudeCodeRuntime().execute(
        "hi", model="claude-sonnet-4-6", execution_id=f"exec-{uuid.uuid4().hex[:8]}",
        isolated_session=True, resume_session_id=session, auth_override=auth))
    return metadata.session_id


def _task(auth, session=None):
    _text, _raw, _metadata, session_id = asyncio.run(ClaudeCodeRuntime().execute_headless(
        "hi", model="claude-sonnet-4-6", execution_id=f"exec-{uuid.uuid4().hex[:8]}", timeout_seconds=60,
        resume_session_id=session, persist_session=True, auth_override=auth))
    return session_id


DOORS = pytest.mark.parametrize("turn", [_own_chat, _person_chat, _task])


@DOORS
@pytest.mark.parametrize("first, then", [
    pytest.param(SUB_A, SUB_B, id="another-subscription"),
    pytest.param(SUB_A, KEY, id="the-platform-key"),
    pytest.param(KEY, SUB_A, id="back-to-a-subscription"),
])
def test_a_conversation_continues_on_another_credential(stopping_cli, turn, first, then):
    started = turn(first)
    continued = turn(then, started)
    assert continued == started
    run = stopping_cli.runs()[-1]
    assert run[run.index("--resume") + 1] == started, "the turn started over instead of continuing"


@DOORS
def test_only_a_resume_carries_the_opt_out(stopping_cli, turn):
    started = turn(SUB_A)
    assert FLAG not in stopping_cli.runs()[-1]
    turn(SUB_A, started)
    assert stopping_cli.runs()[-1].count(FLAG) == 1


def test_the_stand_in_stops_without_the_opt_out(stopping_cli, monkeypatch):
    """The control: the pairings above fail when the flag is missing."""
    from agent_server.services import headless_executor

    monkeypatch.setattr(headless_executor, "resume_args", lambda session: ("--resume", session))
    started = _task(SUB_A)
    with pytest.raises(HTTPException) as stopped:
        _task(SUB_B, started)
    assert "belongs to another account" in str(stopped.value.detail)


def test_the_image_pins_a_cli_that_knows_the_flag():
    """An older CLI exits on an unknown option, so every resume would fail."""
    pinned = re.search(r"^ARG CLAUDE_CODE_VERSION=(\S+)$", _DOCKERFILE.read_text(), re.M).group(1)
    assert tuple(map(int, pinned.split("."))) >= FIRST_CLI_WITH_THE_FLAG
